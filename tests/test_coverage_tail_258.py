"""`Community` in `app/models.py`: who may invite somebody (`can_invite`), the subscriber count shown, whether somebody
has posted there (`has_poster`), and the two formats its flair is published in.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.constants import (INVITE_MEMBERS_ONLY, INVITE_MODS_ONLY, INVITE_OWNER_ONLY)
from app.models import Community, CommunityMember, Site
from tests.factories import (make_community, make_community_flair, make_community_member,
                             make_instance, make_post, make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('inviteland')
    owner = make_user(api_baseline.instance_local, 'the_owner', local=True)
    moderator = make_user(api_baseline.instance_local, 'the_mod', local=True)
    member = make_user(api_baseline.instance_local, 'a_member', local=True)
    stranger = make_user(api_baseline.instance_local, 'a_stranger', local=True)
    db.session.commit()
    owner_row = make_community_member(owner, community, is_moderator=True)
    owner_row.is_owner = True
    make_community_member(moderator, community, is_moderator=True)
    make_community_member(member, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, owner=owner,
                           moderator=moderator, member=member, stranger=stranger,
                           baseline=api_baseline)


class TestWhoMayInviteSomebody:
    """Each setting is a separate check, and a mistake in one lets more people invite, not fewer."""

    def _can(self, env, who):
        return env.community.can_invite(who)

    def test_with_no_restriction_anybody_signed_in_may_invite(self, env):
        """A community that has not chosen a setting is open, even to an account that is not a member."""
        env.community.invitations = None
        db.session.commit()

        assert self._can(env, env.stranger) is True

    def test_members_only_admits_members_and_refuses_strangers(self, env):
        env.community.invitations = INVITE_MEMBERS_ONLY
        db.session.commit()

        assert self._can(env, env.member) is True
        assert self._can(env, env.stranger) is False

    def test_mods_only_refuses_an_ordinary_member(self, env):
        env.community.invitations = INVITE_MODS_ONLY
        db.session.commit()

        assert self._can(env, env.moderator) is True
        assert self._can(env, env.member) is False

    def test_owner_only_refuses_a_moderator(self, env):
        env.community.invitations = INVITE_OWNER_ONLY
        db.session.commit()

        assert self._can(env, env.owner) is True
        assert self._can(env, env.moderator) is False

    def test_an_anonymous_visitor_may_never_invite(self, env):
        """Called with no argument, as templates do."""
        env.community.invitations = None
        db.session.commit()

        with env.app.test_request_context('/'):
            assert env.community.can_invite() is False

    def test_an_anonymous_visitor_is_not_a_member(self, env):
        """The members-only setting relies on this answer."""
        with env.app.test_request_context('/'):
            from flask_login import current_user

            assert env.community.is_member(current_user) is False


class TestTheSubscriberCountShown:
    """`humanize_subscribers`, for the total and the local count."""

    @pytest.fixture(autouse=True)
    def a_locale(self, env):
        """`humanize_number` reads `g.locale`, which `before_request` sets and these direct calls do not run."""
        g.locale = 'en'
        yield
        if hasattr(g, 'locale'):
            del g.locale

    def test_the_total_across_instances_is_shown_by_default(self, env):
        """The total includes subscribers the community's own server reports."""
        env.community.subscriptions_count = 12
        env.community.total_subscriptions_count = 1215
        db.session.commit()

        # The format rounds to thousands, which is enough to show which column was read.
        assert env.community.humanize_subscribers() == '1K'

    def test_the_local_count_is_shown_when_asked_for(self, env):
        env.community.subscriptions_count = 12
        env.community.total_subscriptions_count = 1215
        db.session.commit()

        assert env.community.humanize_subscribers(total=False) == '12'

    def test_a_missing_total_falls_back_to_the_local_count(self, env):
        """The total is NULL for a community whose server has never reported one."""
        env.community.subscriptions_count = 7
        env.community.total_subscriptions_count = None
        db.session.commit()

        assert env.community.humanize_subscribers() == '7'

    def test_a_caller_may_supply_the_number(self, env):
        """Listing pages already have the count from their own query."""
        assert env.community.humanize_subscribers(value=2500) == '2K'

    def test_a_supplied_zero_is_used_rather_than_the_column(self, env):
        """A truthiness test would drop the 0 and read the column."""
        env.community.total_subscriptions_count = 999
        db.session.commit()

        assert env.community.humanize_subscribers(value=0) == '0'


class TestWhetherSomebodyHasPostedThere:
    """`has_poster` decides whether a banned person is notified. It looks at replies only when there are no posts."""

    def test_somebody_with_a_post_has_posted(self, env):
        make_post(env.community, env.member, ap_id='https://test.piefed.local/i/1')
        db.session.commit()

        assert env.community.has_poster(env.member)

    def test_somebody_with_only_a_reply_has_posted_too(self, env):
        post = make_post(env.community, env.owner, ap_id='https://test.piefed.local/i/2')
        db.session.commit()
        make_post_reply(post, env.member, body='only a reply')
        db.session.commit()

        assert env.community.has_poster(env.member)

    def test_somebody_who_has_done_neither_has_not(self, env):
        assert not env.community.has_poster(env.stranger)

    def test_a_post_in_another_community_does_not_count(self, env):
        """Otherwise a ban from one community would notify somebody who has only posted in others."""
        elsewhere = make_community('otherland')
        db.session.commit()
        make_community_member(env.member, elsewhere)
        make_post(elsewhere, env.member, ap_id='https://test.piefed.local/i/3')
        db.session.commit()

        assert not env.community.has_poster(env.member)


class TestTheTwoFlairFormatsPublished:
    """The same fields under two sets of names: version 1 is Lemmy's `lemmy:CommunityTag` with snake_case keys, version
    2 is `CommunityPostTag` with camelCase. A peer reading one finds nothing in the other.
    """

    @pytest.fixture
    def flaired(self, env):
        flair = make_community_flair(env.community, 'Spoilers')
        flair.text_color = '#ffffff'
        flair.background_color = '#000000'
        flair.blur_images = True
        db.session.commit()
        env.flair = flair
        return env

    def test_version_one_uses_lemmys_names(self, flaired):
        entry = flaired.community.flair_for_ap(version=1)[0]

        assert entry['type'] == 'lemmy:CommunityTag'
        assert entry['display_name'] == 'Spoilers'
        assert entry['text_color'] == '#ffffff'
        assert entry['background_color'] == '#000000'
        assert entry['blur_images'] is True
        assert entry['id'].startswith(flaired.app.config['SERVER_URL'])

    def test_version_two_uses_the_newer_names(self, flaired):
        entry = flaired.community.flair_for_ap(version=2)[0]

        assert entry['type'] == 'CommunityPostTag'
        assert entry['preferredUsername'] == 'Spoilers'
        assert entry['textColor'] == '#ffffff'
        assert entry['backgroundColor'] == '#000000'
        assert entry['blurImages'] is True
        assert entry['id'] == flaired.flair.get_ap_id()

    def test_version_one_is_the_default(self, flaired):
        assert flaired.community.flair_for_ap() == \
            flaired.community.flair_for_ap(version=1)

    def test_an_unknown_version_publishes_nothing(self, flaired):
        assert flaired.community.flair_for_ap(version=3) == []

    def test_a_community_with_no_flair_publishes_nothing(self, env):
        assert env.community.flair_for_ap(version=1) == []
        assert env.community.flair_for_ap(version=2) == []
