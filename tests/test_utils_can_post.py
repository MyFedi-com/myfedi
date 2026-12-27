"""app/utils.py's can_create_post and can_create_post_reply: who may post, and who may reply, in a community.

The two are nearly the same chain of checks, but not mirrors: for example, replies have no limit for new accounts and no
`restricted_to_mods` check. Each test changes one condition and keeps the rest eligible, because the loss of one half of
a compound check would otherwise go unnoticed.

User 1 always counts as an admin and passes most checks, so many tests first make another user to take that id.
"""
from datetime import timedelta

import pytest
from flask import g

from app import db
from app.constants import ALLOWLIST_INTENSE
from app.models import AllowedInstances, BannedInstances, Role, role_grant, utcnow
from app.utils import can_create_post, can_create_post_reply, get_setting, set_setting
from tests.factories import (ban_user_from_community, make_community, make_community_member,
                             make_instance, make_instance_ban, make_user)


def _make_admin(user):
    """Gives `user` the built-in Admin role, so that being an admin does not rest on having id 1."""
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


class TestCanCreatePostContentAndUserGuards:
    """No community, no user, or a banned user."""

    def test_content_is_none_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'nocontent', local=True, with_keys=True)
        assert can_create_post(user, None) is False

    def test_user_is_none_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        make_user(None, 'owner', local=True)  # occupies id 1, make_community()'s owner FK
        community = make_community('postland1')
        assert can_create_post(None, community) is False

    def test_a_banned_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'banneduser', local=True, with_keys=True)
        user.banned = True
        community = make_community('postland2')
        assert can_create_post(user, community) is False


class TestCanCreatePostBanPosts:
    """`ban_posts` on a local account."""

    def test_ban_posts_is_not_refused(self, app, db_session):
        """It holds a local account's posts for review instead of refusing them. A remote account's are refused."""
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'banpost', local=True, with_keys=True)
        user.ban_posts = True
        community = make_community('postland3')
        assert can_create_post(user, community) is True


class TestCanCreatePostLocalBranch:
    """A local user must be verified and have a private key to sign with."""

    def test_an_ordinary_verified_local_user_may_post(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'localposter', local=True, with_keys=True)
        community = make_community('postland4')
        assert can_create_post(user, community) is True

    def test_an_unverified_local_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'unverified', local=True, with_keys=True)
        user.verified = False
        community = make_community('postland5')
        assert can_create_post(user, community) is False

    def test_a_local_user_with_no_private_key_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'nokey', local=True, with_keys=False)
        community = make_community('postland6')
        assert can_create_post(user, community) is False


class TestCanCreatePostRemoteBranch:
    """A remote user is judged by their instance. Without an allowlist setting that is the list of banned instances. It
    is looked up by `ap_domain`, which make_user leaves unset.
    """

    def test_a_remote_user_from_a_banned_instance_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1: local instance
        remote = make_instance('banned.example')  # id 2
        user = make_user(remote, 'frombanned')
        user.ap_domain = remote.domain
        db.session.add(BannedInstances(domain=remote.domain))
        db.session.commit()
        community = make_community('postland7')
        assert can_create_post(user, community) is False

    def test_a_remote_user_from_a_permitted_instance_is_allowed(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1: local instance
        remote = make_instance('permitted.example')  # id 2
        user = make_user(remote, 'frompermitted')
        user.ap_domain = remote.domain
        community = make_community('postland8')
        assert can_create_post(user, community) is True


class TestCanCreatePostGSiteMutation:
    """The remote branch fills in `g.site` when the request has none. A side effect of a permission check, pinned here
    as it stands.
    """

    def test_g_site_already_set_is_left_alone(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('gsitealready.example')  # id 2
        user = make_user(remote, 'gsiteuser')
        user.ap_domain = remote.domain
        community = make_community('postland_gsite1')
        with app.test_request_context('/'):
            sentinel = object()
            g.site = sentinel
            assert can_create_post(user, community) is True
            assert g.site is sentinel

    def test_g_site_is_populated_as_a_side_effect_when_absent(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('gsiteabsent.example')  # id 2
        user = make_user(remote, 'gsiteuser2')
        user.ap_domain = remote.domain
        community = make_community('postland_gsite2')
        with app.test_request_context('/'):
            assert not hasattr(g, 'site')
            assert can_create_post(user, community) is True
            assert hasattr(g, 'site')
            assert g.site.id == 1


class TestCanCreatePostAllowlistMode:
    """Only the allowlist setting and the intense mode together replace the banned-instance check with the allowlist."""

    def test_intense_allowlist_refuses_an_unlisted_instance(self, app, db_session, site):
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', True)
            site.allowlist_mode = ALLOWLIST_INTENSE
            db.session.commit()
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('unlisted.example')  # id 2
            user = make_user(remote, 'unlisted')
            user.ap_domain = remote.domain
            community = make_community('postland9')
            assert can_create_post(user, community) is False
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()

    def test_intense_allowlist_permits_an_allowed_instance(self, app, db_session, site):
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', True)
            site.allowlist_mode = ALLOWLIST_INTENSE
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('allowed.example')  # id 2
            db.session.add(AllowedInstances(domain=remote.domain))
            db.session.commit()
            user = make_user(remote, 'allowedone')
            user.ap_domain = remote.domain
            community = make_community('postland10')
            assert can_create_post(user, community) is True
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()

    def test_use_allowlist_off_ignores_intense_mode(self, app, db_session, site):
        """The mode alone is not enough."""
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', False)
            site.allowlist_mode = ALLOWLIST_INTENSE
            db.session.commit()
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('unlisted2.example')  # id 2, not on any allowlist
            user = make_user(remote, 'stillallowed')
            user.ap_domain = remote.domain
            community = make_community('postland11')
            # Falls through to instance_banned(), which is False since
            # BannedInstances is empty -- permitted, even though this
            # instance would fail instance_allowed().
            assert can_create_post(user, community) is True
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()


class TestCanCreatePostNewAccountRateLimit:
    """A remote account may make a few posts in its first day. Without the count a new user could never post; without
    the age the limit would last for ever.
    """

    def test_a_new_remote_user_with_three_posts_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('newposter.example')  # id 2
        user = make_user(remote, 'threeposts')
        user.ap_domain = remote.domain
        user.post_count = 3
        community = make_community('postland12')
        assert can_create_post(user, community) is True

    def test_a_new_remote_user_with_four_posts_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('overposter.example')  # id 2
        user = make_user(remote, 'fourposts')
        user.ap_domain = remote.domain
        user.post_count = 4
        community = make_community('postland13')
        assert can_create_post(user, community) is False

    def test_an_old_remote_user_with_many_posts_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('veteran.example')  # id 2
        user = make_user(remote, 'veteranposter')
        user.ap_domain = remote.domain
        user.post_count = 400
        user.created = utcnow() - timedelta(days=2)
        community = make_community('postland14')
        assert can_create_post(user, community) is True


class TestCanCreatePostContentBanned:
    """A banned community takes no posts."""

    def test_a_banned_community_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'contentbanned', local=True, with_keys=True)
        community = make_community('postland15')
        community.banned = True
        assert can_create_post(user, community) is False


class TestCanCreatePostModeratorAndAdminOrdering:
    """Moderators and admins are let in before `restricted_to_mods` is looked at. The third test shows that the
    restriction does apply to anybody else.
    """

    def test_a_moderator_of_a_restricted_community_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'owner', local=True)  # occupies id 1: keeps the mod
        # below off id 1, so is_admin()'s id==1 special case cannot explain a
        # pass here -- only content.is_moderator(user) can.
        mod = make_user(None, 'modposter', local=True, with_keys=True)
        community = make_community('postland16')
        community.restricted_to_mods = True
        make_community_member(mod, community, is_moderator=True)
        assert can_create_post(mod, community) is True

    def test_an_admin_of_a_restricted_community_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'owner2', local=True)  # occupies id 1, so the admin
        # below is proved by a real Admin role, not the id==1 special case.
        admin = make_user(None, 'adminposter', local=True, with_keys=True)
        _make_admin(admin)
        community = make_community('postland17')
        community.restricted_to_mods = True
        assert can_create_post(admin, community) is True

    def test_a_non_moderator_is_refused_by_restricted_to_mods(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'owner3', local=True)  # occupies id 1
        user = make_user(None, 'ordinaryposter', local=True, with_keys=True)
        community = make_community('postland18')
        community.restricted_to_mods = True
        assert can_create_post(user, community) is False


class TestCanCreatePostLocalOnly:
    """A local-only community takes posts from local users only."""

    def test_local_only_refuses_a_remote_user(self, app, db_session):
        """The check comes after the one that lets admins in, so the user must not have id 1."""
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'filler', local=True)  # occupies id 1, off is_admin()'s path
        remote = make_instance('remoteposter.example')  # id 2
        user = make_user(remote, 'remotelocalonly')
        user.ap_domain = remote.domain
        community = make_community('postland19')
        community.local_only = True
        assert can_create_post(user, community) is False

    def test_local_only_permits_a_local_user(self, app, db_session):
        """Again not id 1, who would pass whatever the check said."""
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'filler2', local=True)  # occupies id 1
        user = make_user(None, 'locallocalonly', local=True, with_keys=True)
        community = make_community('postland20')
        community.local_only = True
        assert can_create_post(user, community) is True


class TestCanCreatePostBans:
    """A ban from the community or from its whole instance. Admins are let in before either is looked at, so the user
    must not have id 1.
    """

    def test_a_community_ban_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        make_user(None, 'filler', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'commbanned', local=True, with_keys=True)
        community = make_community('postland21')
        ban_user_from_community(user, community)
        assert can_create_post(user, community) is False

    def test_an_instance_ban_is_refused(self, app, db_session):
        """`communities_banned_from` already lists the communities of a banned instance, so that check refuses this one.
        The later `banned_instances` check matters when that list is stale; see tests/test_utils_floor.py.
        """
        make_instance('test.piefed.local', software='piefed')  # id 1: user's instance
        remote = make_instance('communityinstance.example')  # id 2: community's instance
        make_user(None, 'filler2', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'instancebanned', local=True, with_keys=True)
        community = make_community('postland22')
        community.instance_id = remote.id
        db.session.commit()
        make_instance_ban(user, remote)
        assert can_create_post(user, community) is False


class TestCanCreatePostPrivateCommunity:
    """A private community is invite-only, so only its members may post.

    The picker leaves such communities out (tests/test_possible_communities.py), but the field that carries the choice
    comes from the client, so this check is what stops a hand-made submission. Moderators and admins are let in before
    it.
    """

    def test_a_non_member_may_not_post_to_a_private_community(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        make_user(None, 'privfiller', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'privoutsider', local=True, with_keys=True)
        community = make_community('privpostland')
        community.private = True
        db.session.commit()
        assert can_create_post(user, community) is False

    def test_a_member_may_post_to_a_private_community(self, app, db_session):
        """A fix that refused every private community would pass the test above."""
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'privfiller2', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'privinsider', local=True, with_keys=True)
        community = make_community('privpostland2')
        community.private = True
        db.session.commit()
        make_community_member(user, community)
        assert can_create_post(user, community) is True

    def test_a_non_private_community_is_unaffected(self, app, db_session):
        """The same non-member and setup, but the community is not private."""
        make_instance('test.piefed.local', software='piefed')
        make_user(None, 'privfiller3', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'privcontroluser', local=True, with_keys=True)
        community = make_community('privpostland3')
        assert can_create_post(user, community) is True


class TestCanCreatePostReplyUserAndContentGuards:
    """No user, no community, or a banned user."""

    def test_user_is_none_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        make_user(None, 'owner', local=True)  # occupies id 1, make_community()'s owner FK
        community = make_community('replyland1')
        assert can_create_post_reply(None, community) is False

    def test_content_is_none_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'noreplycontent', local=True, with_keys=True)
        assert can_create_post_reply(user, None) is False

    def test_a_banned_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'bannedreplyuser', local=True, with_keys=True)
        user.banned = True
        community = make_community('replyland2')
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyBanComments:
    """Unlike `ban_posts`, `ban_comments` refuses a local account too."""

    def test_ban_comments_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'banreplier', local=True, with_keys=True)
        user.ban_comments = True
        community = make_community('replyland3')
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyLocalBranch:
    """A local user must be verified and have a private key to sign with."""

    def test_an_ordinary_verified_local_user_may_reply(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'localreplier', local=True, with_keys=True)
        community = make_community('replyland4')
        assert can_create_post_reply(user, community) is True

    def test_an_unverified_local_user_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'unverifiedreplier', local=True, with_keys=True)
        user.verified = False
        community = make_community('replyland5')
        assert can_create_post_reply(user, community) is False

    def test_a_local_user_with_no_private_key_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'nokeyreplier', local=True, with_keys=False)
        community = make_community('replyland6')
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyRemoteBranch:
    """A remote user is judged by their instance, as for a post."""

    def test_a_remote_user_from_a_banned_instance_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1: local instance
        remote = make_instance('replybanned.example')  # id 2
        user = make_user(remote, 'fromreplybanned')
        user.ap_domain = remote.domain
        db.session.add(BannedInstances(domain=remote.domain))
        db.session.commit()
        community = make_community('replyland7')
        assert can_create_post_reply(user, community) is False

    def test_a_remote_user_from_a_permitted_instance_is_allowed(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1: local instance
        remote = make_instance('replypermitted.example')  # id 2
        user = make_user(remote, 'fromreplypermitted')
        user.ap_domain = remote.domain
        community = make_community('replyland8')
        assert can_create_post_reply(user, community) is True


class TestCanCreatePostReplyGSiteMutation:
    """The same side effect on `g.site` as in can_create_post, which has its own copy of the code."""

    def test_g_site_already_set_is_left_alone(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('replygsitealready.example')  # id 2
        user = make_user(remote, 'replygsiteuser')
        user.ap_domain = remote.domain
        community = make_community('replyland_gsite1')
        with app.test_request_context('/'):
            sentinel = object()
            g.site = sentinel
            assert can_create_post_reply(user, community) is True
            assert g.site is sentinel

    def test_g_site_is_populated_as_a_side_effect_when_absent(self, app, db_session, site):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('replygsiteabsent.example')  # id 2
        user = make_user(remote, 'replygsiteuser2')
        user.ap_domain = remote.domain
        community = make_community('replyland_gsite2')
        with app.test_request_context('/'):
            assert not hasattr(g, 'site')
            assert can_create_post_reply(user, community) is True
            assert hasattr(g, 'site')
            assert g.site.id == 1


class TestCanCreatePostReplyAllowlistMode:
    """Only the allowlist setting and the intense mode together replace the banned-instance check with the allowlist."""

    def test_intense_allowlist_refuses_an_unlisted_instance(self, app, db_session, site):
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', True)
            site.allowlist_mode = ALLOWLIST_INTENSE
            db.session.commit()
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('replyunlisted.example')  # id 2
            user = make_user(remote, 'replyunlisted')
            user.ap_domain = remote.domain
            community = make_community('replyland9')
            assert can_create_post_reply(user, community) is False
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()

    def test_intense_allowlist_permits_an_allowed_instance(self, app, db_session, site):
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', True)
            site.allowlist_mode = ALLOWLIST_INTENSE
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('replyallowed.example')  # id 2
            db.session.add(AllowedInstances(domain=remote.domain))
            db.session.commit()
            user = make_user(remote, 'replyallowedone')
            user.ap_domain = remote.domain
            community = make_community('replyland10')
            assert can_create_post_reply(user, community) is True
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()

    def test_use_allowlist_off_ignores_intense_mode(self, app, db_session, site):
        """The mode alone is not enough."""
        original_setting = get_setting('use_allowlist')
        original_mode = site.allowlist_mode
        try:
            set_setting('use_allowlist', False)
            site.allowlist_mode = ALLOWLIST_INTENSE
            db.session.commit()
            make_instance('test.piefed.local', software='piefed')  # id 1
            remote = make_instance('replyunlisted2.example')  # id 2, not on any allowlist
            user = make_user(remote, 'replystillallowed')
            user.ap_domain = remote.domain
            community = make_community('replyland11')
            assert can_create_post_reply(user, community) is True
        finally:
            set_setting('use_allowlist', original_setting)
            site.allowlist_mode = original_mode
            db.session.commit()


class TestCanCreatePostReplyNewAccountRateLimitAsymmetry:
    """New accounts are limited in posts but not in replies. Pinned so that adding a limit is a deliberate change."""

    def test_a_very_new_user_may_reply_more_than_three_times(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('replyveryneww.example')  # id 2
        user = make_user(remote, 'veryneweplier')
        user.ap_domain = remote.domain
        # created defaults to utcnow() at insert time in make_user, so this
        # user IS created_very_recently() -- no override needed. A post_count
        # far past can_create_post's threshold of 3 would refuse a POST.
        user.post_count = 400
        community = make_community('replyland12')
        assert can_create_post_reply(user, community) is True


class TestCanCreatePostReplyContentBanned:
    """A banned community takes no replies."""

    def test_a_banned_community_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        user = make_user(None, 'replycontentbanned', local=True, with_keys=True)
        community = make_community('replyland13')
        community.banned = True
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyModeratorAndAdminOrdering:
    """Moderators and admins are let in before `local_only` is looked at. They are remote here, so that check would
    refuse them if it came first.
    """

    def test_a_remote_moderator_of_a_local_only_community_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1: community's instance
        remote = make_instance('replymodinstance.example')  # id 2: moderator's instance
        make_user(None, 'owner', local=True)  # occupies id 1, off is_admin()'s id==1 path
        mod = make_user(remote, 'remotereplymod')
        mod.ap_domain = remote.domain
        community = make_community('replyland14')
        community.local_only = True
        make_community_member(mod, community, is_moderator=True)
        assert can_create_post_reply(mod, community) is True

    def test_an_admin_of_a_local_only_community_is_permitted(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('replyadmininstance.example')  # id 2
        make_user(None, 'owner2', local=True)  # occupies id 1, keeps the admin below
        # off the id==1 special case -- proved by a real Admin role instead.
        admin = make_user(remote, 'remotereplyadmin')
        admin.ap_domain = remote.domain
        _make_admin(admin)
        community = make_community('replyland15')
        community.local_only = True
        assert can_create_post_reply(admin, community) is True

    def test_a_non_moderator_is_refused_by_local_only(self, app, db_session):
        """Shows that the check does apply to this community."""
        make_instance('test.piefed.local', software='piefed')  # id 1
        remote = make_instance('replyordinaryinstance.example')  # id 2
        make_user(None, 'owner3', local=True)  # occupies id 1
        user = make_user(remote, 'ordinaryreplier')
        user.ap_domain = remote.domain
        community = make_community('replyland16')
        community.local_only = True
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyRestrictedToModsAsymmetry:
    """`restricted_to_mods` limits who may post but not who may reply. Pinned so that a change is deliberate."""

    def test_an_ordinary_user_may_reply_in_a_restricted_to_mods_community(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'owner4', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'ordinaryreplierrtm', local=True, with_keys=True)
        community = make_community('replyland17')
        community.restricted_to_mods = True
        assert can_create_post_reply(user, community) is True


class TestCanCreatePostReplyLocalOnly:
    """A local-only community takes replies from local users only. Neither user is a moderator or has id 1, who are let
    in earlier.
    """

    def test_local_only_refuses_a_remote_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'filler', local=True)  # occupies id 1, off is_admin()'s path
        remote = make_instance('replyremoteposter.example')  # id 2
        user = make_user(remote, 'remotereplylocalonly')
        user.ap_domain = remote.domain
        community = make_community('replyland18')
        community.local_only = True
        assert can_create_post_reply(user, community) is False

    def test_local_only_permits_a_local_user(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'filler2', local=True)  # occupies id 1
        user = make_user(None, 'localreplylocalonly', local=True, with_keys=True)
        community = make_community('replyland19')
        community.local_only = True
        assert can_create_post_reply(user, community) is True


class TestCanCreatePostReplyCommunityBan:
    """A user banned from the community may not reply in it."""

    def test_a_community_ban_is_refused(self, app, db_session):
        make_instance('test.piefed.local', software='piefed')  # user.instance_id FK target
        make_user(None, 'filler', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'replycommbanned', local=True, with_keys=True)
        community = make_community('replyland20')
        ban_user_from_community(user, community)
        assert can_create_post_reply(user, community) is False

    def test_an_instance_ban_missing_from_the_cached_community_list_is_refused(self, app, db_session, monkeypatch):
        """`communities_banned_from` is cached for a day, so a new ban of the whole instance may not be in it yet."""
        make_instance('test.piefed.local', software='piefed')  # id 1: user's instance
        remote = make_instance('replycommunityinstance.example')  # id 2: community's instance
        make_user(None, 'filler2', local=True)  # occupies id 1, off is_admin()'s path
        user = make_user(None, 'replyinstancebanned', local=True, with_keys=True)
        community = make_community('replyland21')
        community.instance_id = remote.id
        db.session.commit()
        make_instance_ban(user, remote)
        monkeypatch.setattr('app.utils.communities_banned_from', lambda user_id: [])
        assert can_create_post_reply(user, community) is False


class TestCanCreatePostReplyPrivateCommunity:
    """Only members may comment in a private community, or vote in its polls, which asks the same permission. An
    outsider can still name a post there, by its address.
    """

    @staticmethod
    def _world(remote):
        """A private community and an account that is neither its owner nor an admin."""
        make_instance('test.piefed.local', software='piefed')  # id 1
        make_user(None, 'filler', local=True)  # occupies id 1, off is_admin()'s path
        if remote:
            home = make_instance('replyoutsider.example')
            user = make_user(home, 'replier')
            user.ap_domain = home.domain
        else:
            user = make_user(None, 'replier', local=True, with_keys=True)
        community = make_community('replyprivate')
        community.private = True
        db.session.commit()
        return user, community

    @pytest.mark.parametrize('remote', [False, True])
    def test_a_non_member_is_refused(self, app, db_session, remote):
        user, community = self._world(remote)
        assert can_create_post_reply(user, community) is False

    @pytest.mark.parametrize('remote', [False, True])
    def test_a_member_is_allowed(self, app, db_session, remote):
        user, community = self._world(remote)
        make_community_member(user, community)
        assert can_create_post_reply(user, community) is True

    def test_a_moderator_is_allowed(self, app, db_session):
        user, community = self._world(True)
        make_community_member(user, community, is_moderator=True)
        assert can_create_post_reply(user, community) is True

    def test_a_podcast_may_reply_in_the_community_it_owns(self, app, db_session):
        """It may post there without being a member, so it may answer there too."""
        user, community = self._world(True)
        user.ap_profile_id = community.ap_profile_id = 'https://replyoutsider.example/@podcast'
        community.user_id = user.id
        db.session.commit()
        assert can_create_post_reply(user, community) is True
