"""The filters of the /communities page: bans, blocks, blocked instances, keyword filters, low quality, NSFW and NSFL,
and the local, remote and subscribed selectors. /health2 runs a copy of some of them.

A filter that stopped filtering would still answer 200, so most tests name a community that must be listed and one that
must not.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import (Community, CommunityBan, CommunityBlock, Filter, Instance,
                        InstanceBlock, Site)
from tests.factories import make_community, make_community_member, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.enable_nsfw = True
    g.site.enable_nsfl = True
    # An anonymous client would be sent to log in on a private instance, before any filter runs
    g.site.private_instance = False
    user = make_user(api_baseline.instance_local, 'listtester', local=True)
    user.verified = True
    user.private_key = 'x'
    # `User.hide_nsfw` and `hide_nsfl` default to 1, which overrides the selector. The tests about those preferences
    # set them themselves.
    user.hide_nsfw = 0
    user.hide_nsfl = 0
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, client=client, anonymous=app.test_client(),
                           user=user, baseline=api_baseline, site=g.site)


def listed(response):
    """The titles of the communities the page offers. The tests use single distinctive words as titles, so looking for
    each in the body is enough.
    """
    body = response.get_data(as_text=True)
    return {c.title for c in Community.query.all() if c.title in body}


class TestWhatASignedInViewerIsShown:

    def test_a_community_they_are_banned_from_is_not_listed(self, env):
        """The community must not be advertised to somebody its moderators banned."""
        make_community('permitted')
        banned = make_community('forbidden')
        db.session.add(CommunityBan(user_id=env.user.id, community_id=banned.id))
        db.session.commit()

        names = listed(env.client.get('/communities'))

        assert 'permitted' in names
        assert 'forbidden' not in names

    def test_a_community_they_have_blocked_is_not_listed(self, env):
        make_community('kept')
        blocked = make_community('unwanted')
        db.session.add(CommunityBlock(user_id=env.user.id, community_id=blocked.id))
        db.session.commit()

        names = listed(env.client.get('/communities'))

        assert 'kept' in names
        assert 'unwanted' not in names

    def test_a_community_on_a_blocked_instance_is_not_listed(self, env):
        """The filter is `instance_id NOT IN (...)`, which drops a NULL unless it is allowed for. The third community,
        with no instance, checks that.
        """
        instance = Instance(domain='blocked.example', software='piefed')
        db.session.add(instance)
        db.session.commit()
        make_community('homegrown')
        remote = make_community('faraway')
        remote.instance_id = instance.id
        instanceless = make_community('stateless')
        instanceless.instance_id = None
        db.session.add(InstanceBlock(user_id=env.user.id, instance_id=instance.id))
        db.session.commit()

        names = listed(env.client.get('/communities'))

        assert 'homegrown' in names
        assert 'stateless' in names
        assert 'faraway' not in names

    def test_a_community_matching_a_keyword_filter_is_not_listed(self, env):
        """The keyword is matched against both the name and the title, so one community has it in its title only."""
        env.user.community_keyword_filter = 'cricket'
        make_community('football')
        make_community('cricketclub')
        by_title = make_community('sportsdesk')
        by_title.title = 'cricket news'
        db.session.commit()

        names = listed(env.client.get('/communities'))
        body = env.client.get('/communities').get_data(as_text=True)

        assert 'football' in names
        assert 'cricketclub' not in names
        assert 'cricket news' not in body

    def test_a_low_quality_community_is_hidden_when_they_ask(self, env):
        """It is a preference, so the same community must appear again once it is off."""
        make_community('curated')
        poor = make_community('memedump')
        poor.low_quality = True
        env.user.hide_low_quality = True
        db.session.commit()

        hidden = listed(env.client.get('/communities'))

        env.user.hide_low_quality = False
        db.session.commit()
        shown = listed(env.client.get('/communities'))

        assert 'curated' in hidden and 'memedump' not in hidden
        assert 'memedump' in shown

    def test_the_nsfw_selector_filters_both_ways(self, env):
        """Both values, since a filter stuck on "no" would satisfy the first by itself."""
        make_community('wholesome')
        adult = make_community('spicy')
        adult.nsfw = True
        env.user.hide_nsfw = 0
        db.session.commit()

        without = listed(env.client.get('/communities?nsfw=no'))
        only = listed(env.client.get('/communities?nsfw=yes'))

        assert 'wholesome' in without and 'spicy' not in without
        assert 'spicy' in only and 'wholesome' not in only

    def test_the_viewers_own_nsfw_preference_overrides_the_selector(self, env):
        """Somebody who hides NSFW does not get an NSFW listing from `?nsfw=yes`."""
        make_community('wholesome')
        adult = make_community('spicy')
        adult.nsfw = True
        env.user.hide_nsfw = 1
        db.session.commit()

        names = listed(env.client.get('/communities?nsfw=yes'))

        assert 'wholesome' in names
        assert 'spicy' not in names


class TestTheSelectors:

    def test_remote_only_hides_local_communities(self, env):
        """A local community has no `ap_id`, as the factory leaves it."""
        make_community('townhall')
        remote = make_community('elsewhere')
        remote.ap_id = 'elsewhere@remote.example'
        db.session.commit()

        remote_only = listed(env.client.get('/communities?home_select=remote'))
        local_only = listed(env.client.get('/communities?home_select=local'))

        assert 'elsewhere' in remote_only and 'townhall' not in remote_only
        assert 'townhall' in local_only and 'elsewhere' not in local_only

    def test_subscribed_and_not_subscribed_are_complements(self, env):
        """Each community is in one answer and not in the other."""
        joined = make_community('mine')
        make_community('theirs')
        make_community_member(env.user, joined)
        db.session.commit()

        subscribed = listed(env.client.get('/communities?subscribe_select=subscribed'))
        not_subscribed = listed(
            env.client.get('/communities?subscribe_select=not_subscribed'))

        assert 'mine' in subscribed and 'theirs' not in subscribed
        assert 'theirs' in not_subscribed and 'mine' not in not_subscribed

    def test_a_moderated_community_counts_as_subscribed(self, env):
        """A moderator's membership is not in the list of joined communities, so it takes a lookup of its own."""
        moderated = make_community('mypatch')
        make_community_member(env.user, moderated, is_moderator=True)
        db.session.commit()

        names = listed(env.client.get('/communities?subscribe_select=subscribed'))

        assert 'mypatch' in names

    def test_the_prompt_argument_flashes_an_invitation(self, env):
        response = env.client.get('/communities?prompt=1')

        assert 'You did not choose any topics' in response.get_data(as_text=True)


class TestWhatAnAnonymousViewerIsShown:

    def test_nsfl_is_always_hidden_from_anonymous_viewers(self, env):
        """An anonymous visitor has no preference to read, so NSFL is always hidden."""
        make_community('ordinary')
        nsfl = make_community('grim')
        nsfl.nsfl = True
        db.session.commit()

        names = listed(env.anonymous.get('/communities'))

        assert 'ordinary' in names
        assert 'grim' not in names

    def test_an_anonymous_viewer_can_still_use_the_nsfw_selector(self, env):
        make_community('safeforwork')
        adult = make_community('adultsonly')
        adult.nsfw = True
        db.session.commit()

        without = listed(env.anonymous.get('/communities?nsfw=no'))
        only = listed(env.anonymous.get('/communities?nsfw=yes'))

        assert 'safeforwork' in without and 'adultsonly' not in without
        assert 'adultsonly' in only and 'safeforwork' not in only


class TestTheSiteWideNsfwSwitch:
    """The site can switch NSFW off for everybody. The page then hides NSFW communities, and does not offer the
    All/Yes/No selector either.
    """

    def test_an_instance_with_nsfw_off_does_not_offer_the_selector(self, env):
        env.site.enable_nsfw = False
        db.session.commit()

        body = env.client.get('/communities').get_data(as_text=True)

        assert 'id="nsfw"' not in body

    def test_an_instance_with_nsfw_on_does_offer_it(self, env):
        env.site.enable_nsfw = True
        db.session.commit()

        body = env.client.get('/communities').get_data(as_text=True)

        assert 'id="nsfw"' in body

    def test_nsfw_communities_are_hidden_on_such_an_instance_either_way(self, env):
        env.site.enable_nsfw = False
        make_community('familyfriendly')
        adult = make_community('afterhours')
        adult.nsfw = True
        db.session.commit()

        names = listed(env.client.get('/communities?nsfw=yes'))

        assert 'familyfriendly' in names
        assert 'afterhours' not in names


class TestTheHealthProbeRunsTheSameFilters:
    """/health2 is a performance probe. It builds nearly the same query as the communities page, runs it and throws the
    rows away, so all these tests can see is that it still answers with every filter in use.
    """

    @pytest.fixture
    def filtered(self, env):
        instance = Instance(domain='blocked2.example', software='piefed')
        db.session.add(instance)
        db.session.commit()
        community = make_community('probe')
        community.instance_id = instance.id
        community.nsfw = True
        db.session.add(InstanceBlock(user_id=env.user.id, instance_id=instance.id))
        db.session.add(CommunityBan(user_id=env.user.id, community_id=community.id))
        env.user.community_keyword_filter = 'probe'
        env.user.hide_low_quality = True
        env.user.hide_nsfl = 1
        env.user.hide_nsfw = 0
        db.session.commit()
        return env

    @pytest.mark.parametrize('query', ['', '?nsfw=no', '?nsfw=yes'])
    def test_the_signed_in_probe_answers_with_every_filter_engaged(self, filtered, query):
        response = filtered.client.get(f'/health2{query}')

        assert response.status_code == 200

    @pytest.mark.parametrize('query', ['', '?nsfw=no', '?nsfw=yes'])
    def test_the_anonymous_probe_answers_too(self, filtered, query):
        """An uptime checker is not signed in."""
        response = filtered.anonymous.get(f'/health2{query}')

        assert response.status_code == 200

    def test_the_probe_honours_the_site_nsfw_switch(self, filtered):
        """The probe fills in its default for `nsfw` only when the site allows NSFW."""
        filtered.site.enable_nsfw = True
        db.session.commit()

        assert filtered.anonymous.get('/health2').status_code == 200

        filtered.site.enable_nsfw = False
        db.session.commit()

        assert filtered.anonymous.get('/health2').status_code == 200

    def test_the_probe_honours_the_viewers_own_nsfw_preference(self, filtered):
        filtered.user.hide_nsfw = 1
        db.session.commit()

        assert filtered.client.get('/health2?nsfw=yes').status_code == 200


class TestThePaginationLinksCarryTheNormalisedFilters:
    """Somebody who hides NSFW gets `nsfw=no` in the links to other pages too, not the `nsfw=yes` they asked for. Only
    a list longer than a page has such links, so this makes 101 communities.
    """

    def test_a_forced_filter_is_written_into_the_page_links(self, env):
        env.user.hide_nsfw = 1
        for n in range(101):
            db.session.add(Community(
                name=f'bulk{n}', title=f'bulk{n}', instance_id=1, user_id=1,
                ap_profile_id=f'https://test.piefed.local/c/bulk{n}',
                ap_public_url=f'https://test.piefed.local/c/bulk{n}',
                ap_followers_url=f'https://test.piefed.local/c/bulk{n}/followers',
                ap_domain='test.piefed.local', subscriptions_count=0,
                local_only=False, nsfw=False))
        db.session.commit()

        body = env.client.get('/communities?nsfw=yes').get_data(as_text=True)

        assert 'Next page' in body
        assert 'nsfw=no' in body
        assert 'nsfw=yes' not in body
