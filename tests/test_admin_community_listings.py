"""The four admin community listings: all, no topic, low quality and un-moderated. Also renaming a local community on
its admin edit page.
The sort parameter goes through `safe_order_by`, which has its own tests in tests/test_safe_order_by.py; here it is
shown that the main listing passes its allowlist.
"""
import pytest
from flask import g

from app import db
from app.models import Community, Site
from tests.factories import make_community, make_community_member

LISTINGS = ['/admin/communities', '/admin/communities/no-topic',
            '/admin/communities/low-quality', '/admin/communities/un-moderated']


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = [api_baseline.user1.id]
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(api_baseline.user1.id)
        session['_fresh'] = True
    return SimpleNamespace(baseline=api_baseline, client=client, app=app)


def csrf(app, client):
    """A real CSRF token in the session and in the form: every POST needs one."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def a_community(name, **columns):
    community = make_community(name)
    for key, value in columns.items():
        setattr(community, key, value)
    db.session.commit()
    return community


class TestTheyAnswerAtAll:
    """Who may open each listing."""

    @pytest.mark.parametrize('path', LISTINGS)
    def test_an_admin_gets_the_page(self, env, path):
        assert env.client.get(path).status_code == 200

    @pytest.mark.parametrize('path', LISTINGS)
    def test_an_ordinary_user_is_refused(self, env, path):
        """`permission_required` redirects rather than aborting."""
        with env.client.session_transaction() as session:
            session['_user_id'] = str(env.baseline.user3.id)

        response = env.client.get(path)

        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']

    @pytest.mark.parametrize('path', LISTINGS)
    def test_an_anonymous_visitor_is_refused(self, env, path):
        with env.client.session_transaction() as session:
            session.clear()

        assert env.client.get(path).status_code == 302


class TestWhichCommunitiesEachListingHolds:
    """The filter of each listing."""

    def test_the_main_listing_holds_them_all(self, env):
        a_community('ordinaryone', topic_id=None, low_quality=False,
                    un_moderated=False)

        body = env.client.get('/admin/communities').text

        assert 'ordinaryone' in body

    def test_no_topic_holds_only_those_with_none(self, env):
        from app.models import Topic

        topic = Topic(name='a topic', machine_name='a-topic', num_communities=1)
        db.session.add(topic)
        db.session.commit()
        # Neither name may be inside the other, because the assertions search the whole page.
        a_community('withouttopic', topic_id=None)
        a_community('hasatopic', topic_id=topic.id)

        body = env.client.get('/admin/communities/no-topic').text

        assert 'withouttopic' in body
        assert 'hasatopic' not in body

    def test_low_quality_holds_only_those_flagged(self, env):
        a_community('lowone', low_quality=True)
        a_community('fineone', low_quality=False)

        body = env.client.get('/admin/communities/low-quality').text

        assert 'lowone' in body
        assert 'fineone' not in body

    def test_unmoderated_holds_only_those_flagged(self, env):
        a_community('nobodywatches', un_moderated=True)
        a_community('haswatchers', un_moderated=False)

        body = env.client.get('/admin/communities/un-moderated').text

        assert 'nobodywatches' in body
        assert 'haswatchers' not in body


class TestTheSearchBox:
    """`?search=` on each listing."""

    @pytest.mark.parametrize('path', LISTINGS)
    def test_a_search_narrows_the_list(self, env, path):
        a_community('wantedcommunity', topic_id=None, low_quality=True,
                             un_moderated=True)
        a_community('othercommunity', topic_id=None, low_quality=True,
                    un_moderated=True)

        body = env.client.get(path, query_string={'search': 'wanted'}).text

        assert 'wantedcommunity' in body
        assert 'othercommunity' not in body

    @pytest.mark.parametrize('path', LISTINGS)
    def test_an_empty_search_shows_everything(self, env, path):
        a_community('shownanyway', topic_id=None, low_quality=True,
                    un_moderated=True)

        body = env.client.get(path, query_string={'search': ''}).text

        assert 'shownanyway' in body

    @pytest.mark.parametrize('path', LISTINGS)
    def test_a_search_matching_nothing(self, env, path):
        a_community('present', topic_id=None, low_quality=True, un_moderated=True)

        body = env.client.get(path, query_string={'search': 'zzzznomatch'}).text

        assert 'present' not in body

    def test_the_search_matches_a_title_case_insensitively(self, env):
        community = a_community('casetest')
        community.title = 'MixedCase Title'
        db.session.commit()

        body = env.client.get('/admin/communities',
                              query_string={'search': 'mixedcase'}).text

        assert 'MixedCase Title' in body

    def test_the_main_listing_also_searches_the_ap_id(self, env):
        """So a search by domain works on the main listing."""
        community = a_community('domainsearch')
        community.title = 'Nothing Like The Domain'
        community.ap_id = 'domainsearch@findme.example'
        db.session.commit()

        body = env.client.get('/admin/communities',
                              query_string={'search': 'findme.example'}).text

        assert 'Nothing Like The Domain' in body

    def test_the_filtered_listings_do_not_search_the_ap_id(self, env):
        """A domain finds nothing on them. Pinned so that making them alike is a deliberate change."""
        community = a_community('domainsearch2', low_quality=True)
        community.title = 'Nothing Like The Domain Either'
        community.ap_id = 'domainsearch2@findme2.example'
        db.session.commit()

        body = env.client.get('/admin/communities/low-quality',
                              query_string={'search': 'findme2.example'}).text

        assert 'Nothing Like The Domain Either' not in body


class TestTheSortParameter:
    """Only the main listing takes one; the three siblings order by post_count."""

    @pytest.mark.parametrize('sort_by', ['title ASC', 'title DESC',
                                         'post_count DESC', 'last_active ASC',
                                         'subscriptions_count DESC'])
    def test_an_allowed_sort(self, env, sort_by):
        a_community('sortable')

        response = env.client.get('/admin/communities',
                                  query_string={'sort_by': sort_by})

        assert response.status_code == 200
        assert 'sortable' in response.text

    @pytest.mark.parametrize('sort_by', [
        'id',                                  # a real column, not allowed
        'title; DROP TABLE community',         # the injection the allowlist exists for
        'nonexistent_column DESC',
        '',
        'title SIDEWAYS',                      # an unknown direction
    ])
    def test_a_sort_the_allowlist_refuses_still_answers(self, env, sort_by):
        """It falls back to a default order instead of raising."""
        a_community('stillhere')

        response = env.client.get('/admin/communities',
                                  query_string={'sort_by': sort_by})

        assert response.status_code == 200
        assert 'stillhere' in response.text

    ALLOWED = ['title', 'topic_id', 'subscriptions_count', 'show_popular',
               'show_all', 'post_count', 'content_retention', 'nsfw',
               'post_reply_count', 'last_active']

    def two_communities_differing_in_everything(self, env):
        """One community low in every sortable column and one high. A refused sort still renders a 200 with the same
        rows, so only the order tells an allowed field from a refused one."""
        from datetime import datetime

        from app.models import Topic

        low_topic = Topic(name='low topic', machine_name='low-topic',
                          num_communities=1)
        high_topic = Topic(name='high topic', machine_name='high-topic',
                           num_communities=1)
        db.session.add_all([low_topic, high_topic])
        db.session.commit()

        low = a_community('sortlow')
        high = a_community('sorthigh')
        for community, topic, number, flag, when in (
                (low, low_topic, 1, False, datetime(2020, 1, 1)),
                (high, high_topic, 99, True, datetime(2026, 1, 1))):
            community.title = 'AAA low' if community is low else 'ZZZ high'
            community.topic_id = topic.id
            community.subscriptions_count = number
            community.post_count = number
            community.post_reply_count = number
            community.content_retention = number
            community.show_popular = flag
            community.show_all = flag
            community.nsfw = flag
            community.last_active = when
        db.session.commit()
        # Every other community must sort between these two, or outside them.
        for other in Community.query.filter(Community.id.notin_([low.id, high.id])):
            other.title = 'MMM other'
            other.topic_id = None
            other.subscriptions_count = 50
            other.post_count = 50
            other.post_reply_count = 50
            other.content_retention = 50
            other.last_active = datetime(2023, 1, 1)
        db.session.commit()
        return low, high

    @pytest.mark.parametrize('field', ALLOWED)
    def test_each_allowed_field_really_sorts(self, env, field):
        low, high = self.two_communities_differing_in_everything(env)

        ascending = env.client.get(
            '/admin/communities', query_string={'sort_by': f'{field} ASC'}).text
        descending = env.client.get(
            '/admin/communities', query_string={'sort_by': f'{field} DESC'}).text

        assert ascending.index('sortlow') < ascending.index('sorthigh'), field
        assert descending.index('sorthigh') < descending.index('sortlow'), field

    @pytest.mark.parametrize('sort_by', ['id DESC', 'id ASC',
                                         'nonexistent_column ASC'])
    def test_a_refused_sort_falls_back_to_the_same_order(self, env, sort_by):
        """The fallback is the alphabetically first allowed field, descending: `content_retention` here. `id` is a real
        column left out of the allowlist, so both its directions give that same order."""
        low, high = self.two_communities_differing_in_everything(env)

        body = env.client.get('/admin/communities',
                              query_string={'sort_by': sort_by}).text

        assert body.index('sorthigh') < body.index('sortlow')

    def test_an_unknown_direction_means_ascending(self, env):
        """This sort is not refused: the field is allowed, and any direction but 'desc' reads as ascending."""
        low, high = self.two_communities_differing_in_everything(env)

        body = env.client.get('/admin/communities',
                              query_string={'sort_by': 'title SIDEWAYS'}).text

        assert body.index('sortlow') < body.index('sorthigh')

    def test_the_two_directions_differ(self, env):
        first = a_community('aaasortfirst')
        first.title = 'AAA First'
        second = a_community('zzzsortlast')
        second.title = 'ZZZ Last'
        db.session.commit()

        ascending = env.client.get('/admin/communities',
                                   query_string={'sort_by': 'title ASC'}).text
        descending = env.client.get('/admin/communities',
                                    query_string={'sort_by': 'title DESC'}).text

        assert ascending.index('AAA First') < ascending.index('ZZZ Last')
        assert descending.index('ZZZ Last') < descending.index('AAA First')


class TestPaging:
    """A page holds 500 or 1000 rows, too many to create here, so only the first page and one past the end are asked
    for."""

    @pytest.mark.parametrize('path', LISTINGS)
    def test_page_one_offers_no_previous(self, env, path):
        a_community('onepager', topic_id=None, low_quality=True, un_moderated=True)

        body = env.client.get(path, query_string={'page': 1}).text

        assert 'page=0' not in body

    @pytest.mark.parametrize('path', LISTINGS)
    def test_a_page_beyond_the_end_is_empty_rather_than_an_error(self, env, path):
        a_community('beyond', topic_id=None, low_quality=True, un_moderated=True)

        response = env.client.get(path, query_string={'page': 99})

        assert response.status_code == 200
        assert 'beyond' not in response.text


class TestRenamingALocalCommunity:
    """`admin_community_edit` writes `community.name` from the form's `url` field. The name is half of a local
    community's ActivityPub identity, so its URLs have to follow it: activities would otherwise cite one that no longer
    resolves."""

    def edit(self, env, community, **overrides):
        data = {'csrf_token': csrf(env.app, env.client),
                'url': community.name, 'title': community.title or 'A Title',
                'description': '', 'rules': '', 'content_retention': -1,
                'topic': -1, 'default_layout': '', 'posting_warning': '',
                'downvote_accept_mode': 0}
        data.update(overrides)
        return env.client.post(f'/admin/community/{community.id}/edit', data=data)

    @pytest.fixture(autouse=True)
    def undetermined_language(self, env):
        """Every path that saves a community appends the `und` Language. The database seed creates the row in
        production; without it the append of None is a FlushError."""
        from app.models import Language

        existing = Language.query.filter(Language.code == 'und').first()
        if existing is None:
            existing = Language(code='und', name='Undetermined')
            db.session.add(existing)
            db.session.commit()
        return existing

    def a_local_community(self, env, name='beforerename'):
        community = a_community(name)
        community.ap_id = None
        community.instance_id = 1
        community.ap_featured_url = f'https://test.piefed.local/c/{name}/featured'
        community.ap_moderators_url = f'https://test.piefed.local/c/{name}/moderators'
        db.session.commit()
        assert community.is_local()
        return community

    def test_the_name_changes(self, env):
        community = self.a_local_community(env)

        response = self.edit(env, community, url='afterrename')

        assert response.status_code == 302
        db.session.refresh(community)
        assert community.name == 'afterrename'

    def test_every_activitypub_url_follows_the_name(self, env):
        community = self.a_local_community(env)

        self.edit(env, community, url='afterrename')

        db.session.refresh(community)
        base = 'https://test.piefed.local/c/afterrename'
        assert community.ap_profile_id == base
        assert community.ap_public_url == base
        assert community.ap_followers_url == f'{base}/followers'
        assert community.ap_featured_url == f'{base}/featured'
        assert community.ap_moderators_url == f'{base}/moderators'

    def test_the_old_name_is_not_left_anywhere(self, env):
        community = self.a_local_community(env)

        self.edit(env, community, url='afterrename')

        db.session.refresh(community)
        for column in ('ap_profile_id', 'ap_public_url', 'ap_followers_url',
                       'ap_featured_url', 'ap_moderators_url'):
            assert 'beforerename' not in (getattr(community, column) or ''), column

    def test_the_new_name_resolves_and_the_old_one_does_not(self, env):
        community = self.a_local_community(env)

        self.edit(env, community, url='afterrename')

        assert env.client.get('/c/afterrename').status_code == 200
        # Not a 404: `/c/<actor>` redirects when it cannot resolve the name.
        assert env.client.get('/c/beforerename').status_code != 200

    def test_saving_without_changing_the_name_leaves_the_urls_alone(self, env):
        """An ordinary save must not rewrite a stored URL, even one that does not follow this route's scheme."""
        community = self.a_local_community(env)
        community.ap_profile_id = 'https://test.piefed.local/c/beforerename?legacy=1'
        db.session.commit()
        make_community_member(env.baseline.user1, community, is_moderator=True)   # its text is its moderators'

        self.edit(env, community, title='A New Title')

        db.session.refresh(community)
        assert community.title == 'A New Title'
        assert community.ap_profile_id == \
            'https://test.piefed.local/c/beforerename?legacy=1'

    def test_a_remote_communitys_urls_are_never_rewritten(self, env):
        """A remote community's URLs belong to the server that publishes it."""
        community = a_community('remoteone')
        community.ap_id = 'remoteone@peer.example'
        community.ap_profile_id = 'https://peer.example/c/remoteone'
        community.ap_public_url = 'https://peer.example/c/remoteone'
        community.ap_domain = 'peer.example'
        community.instance_id = env.baseline.instance_remote.id
        db.session.commit()
        assert not community.is_local()

        self.edit(env, community, url='renamedremote')

        db.session.refresh(community)
        assert community.ap_profile_id == 'https://peer.example/c/remoteone'
        assert community.ap_public_url == 'https://peer.example/c/remoteone'
        assert community.ap_domain == 'peer.example'

    def test_the_domain_is_set_for_a_local_rename(self, env):
        community = self.a_local_community(env)
        community.ap_domain = 'stale.example'
        db.session.commit()

        self.edit(env, community, url='afterrename')

        db.session.refresh(community)
        assert community.ap_domain == 'test.piefed.local'
