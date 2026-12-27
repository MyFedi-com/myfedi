"""A private instance's RSS feeds: 404 for anyone without a member's RSS token in the url.

A feed reader has no session and can't follow a redirect to a login form, so a session does not open a feed and there is
no redirect. A decorator makes the check ahead of the actor lookup, the rate limiter and the response cache: after a
lookup it would tell the caller whether the object exists, and behind the cache it might never run. The front page's
feed, which has no cache, checks inside the function.
"""
import pytest
from flask import g

from app import db
from app.models import Domain, Post, Site, Tag, Topic, User
from tests.factories import (make_community, make_feed_item, make_local_feed, make_instance,
                             make_post, make_site, make_user)

HOST = 'test.piefed.local'
SECRET = 'SECRET TITLE'


@pytest.fixture
def seeded(app, db_session):
    """One post that every feed here can reach: it has a community, an author, a tag and a domain, and its community is
    under a topic and in a feed.
    """
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    instance = make_instance(HOST, software='piefed')
    author = make_user(instance, 'author', local=True)
    author.ap_profile_id = f'https://{HOST}/u/author'
    author.ap_public_url = f'https://{HOST}/u/author'
    author.ap_domain = HOST
    author.profile_community_posts = True   # the user's feed carries community posts only with this on
    community = make_community('general')
    community.private = False
    post = make_post(community, author, f'https://{HOST}/p/1', title=SECRET)
    tag = Tag(name='thetag', display_as='thetag')
    topic = Topic(name='Topic', machine_name='thetopic')
    domain = Domain(name='example.com', banned=False)
    db.session.add_all([tag, topic, domain])
    db.session.commit()
    db.session.execute(db.text('INSERT INTO post_tag (post_id, tag_id) VALUES (:p, :t)'),
                       {'p': post.id, 't': tag.id})
    community.topic_id = topic.id
    post.domain_id = domain.id
    # The feed needs a member community: `show_feed_rss` answers 404 for an empty feed whatever the privacy setting,
    # which would hide a missing check.
    feed = make_local_feed('thefeed', public=True)   # `show_feed_rss` looks a local feed up by its name on this domain
    make_feed_item(feed, community)
    db.session.commit()
    return SimpleNamespace(site=site, community=community, author=author, post=post,
                           feed=feed)


# Every RSS endpoint, by the url an anonymous reader would use.
FEEDS = {
    'a community': '/community/general/feed',
    'a user': '/u/author/feed',
    'a tag': '/tag/thetag/feed',
    'a domain': '/d/example.com/feed',
    'a topic': '/topic/thetopic.rss',
    'a feed': '/f/thefeed.rss',
    'the front page': '/index/feed',
}


class TestAPrivateInstance:
    """No feed opens without a token."""
    @pytest.mark.parametrize('name', list(FEEDS))
    def test_no_rss_endpoint_serves_anything(self, app, seeded, name):
        seeded.site.private_instance = True
        db.session.commit()

        response = app.test_client().get(FEEDS[name])

        assert response.status_code == 404
        assert SECRET not in response.get_data(as_text=True)

    @pytest.mark.parametrize('name', list(FEEDS))
    def test_not_even_for_a_logged_in_member(self, app, seeded, name):
        seeded.site.private_instance = True
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True

        response = client.get(FEEDS[name])

        assert response.status_code == 404


class TestAMembersRssToken:
    """A member's own RSS token in the url opens a private instance's feeds."""

    @pytest.mark.parametrize('name', list(FEEDS))
    def test_a_valid_token_opens_every_feed(self, app, seeded, name):
        seeded.site.private_instance = True
        seeded.author.rss_token = 'a-members-rss-token'
        db.session.commit()

        response = app.test_client().get(FEEDS[name] + '?token=a-members-rss-token')

        assert response.status_code == 200

    @pytest.mark.parametrize('banned, deleted, token', [
        (False, False, 'not-anyones-token'),
        (True, False, 'a-members-rss-token'),
        (False, True, 'a-members-rss-token'),
    ])
    def test_a_wrong_token_or_one_from_a_banned_or_deleted_account_does_not(
            self, app, seeded, banned, deleted, token):
        seeded.site.private_instance = True
        seeded.author.rss_token = 'a-members-rss-token'
        seeded.author.banned = banned
        seeded.author.deleted = deleted
        db.session.commit()

        response = app.test_client().get('/community/general/feed?token=' + token)

        assert response.status_code == 404


PAGES = {
    'a community': ('/c/general', '/community/general/feed'),
    'a user': ('/u/author', '/u/author/feed'),
    'a tag': ('/tag/thetag', '/tag/thetag/feed'),
    'a domain': ('/d/example.com', '/d/{domain_id}/feed'),
    'a topic': ('/topic/thetopic', '/topic/thetopic.rss'),
}


class TestThePagesRssLinks:
    """On a private instance, the RSS link that a page shows a member carries their token, so it works in a feed reader
    as it is. A public instance's links stay bare.
    """

    def _page(self, app, seeded, name, private):
        """The HTML of the named page, as the signed-in author sees it."""
        seeded.site.private_instance = private
        seeded.author.rss_token = 'a-members-rss-token'
        seeded.author.post_count = 1     # the user and domain pages link a feed only when there are posts
        Domain.query.filter_by(name='example.com').one().post_count = 1
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True
        response = client.get(PAGES[name][0])
        assert response.status_code == 200
        return response.get_data(as_text=True)

    @pytest.mark.parametrize('name', list(PAGES))
    def test_a_private_instances_rss_link_carries_the_members_token(self, app, seeded, name):
        html = self._page(app, seeded, name, private=True)

        domain_id = Domain.query.filter_by(name='example.com').one().id
        assert PAGES[name][1].format(domain_id=domain_id) + '?token=a-members-rss-token"' in html

    def test_a_member_with_no_token_yet_gets_one_on_the_page(self, app, seeded):
        """The token is created wherever the link is rendered, so the first page a member visits already has a working
        link.
        """
        seeded.site.private_instance = True
        seeded.author.rss_token = None
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True
        html = client.get('/c/general').get_data(as_text=True)

        token = db.session.get(User, seeded.author.id).rss_token
        assert token
        assert f'/community/general/feed?token={token}"' in html

    @pytest.mark.parametrize('name', list(PAGES))
    def test_a_public_instances_rss_link_does_not(self, app, seeded, name):
        html = self._page(app, seeded, name, private=False)

        assert 'a-members-rss-token' not in html


class TestAPublicInstance:
    """The controls: a 404 for everyone would pass the tests above."""
    @pytest.mark.parametrize('name', ['a community', 'a user', 'a tag', 'a domain',
                                      'a topic', 'a feed'])
    def test_every_feed_still_publishes(self, app, seeded, name):
        seeded.site.private_instance = False
        db.session.commit()

        response = app.test_client().get(FEEDS[name])

        assert response.status_code == 200
        assert SECRET in response.get_data(as_text=True)

    def test_the_front_page_feed_still_publishes(self, app, seeded):
        seeded.site.private_instance = False
        db.session.commit()

        response = app.test_client().get('/index/feed')

        assert response.status_code == 200


class TestTheCachedRoutes:
    """Some feeds carry `@cache.cached`, which answers from its store without calling the function. So the check has to
    be a decorator outside it, or a body cached while the instance was public would be served after it went private.

    `get_site_as_dict` is memoized too. These tests drop that memo when they change the setting, so that only the
    response cache is measured.
    """

    CACHED = {'a community': '/community/general/feed',
              'a user': '/u/author/feed',
              'a topic': '/topic/thetopic.rss'}

    @pytest.fixture(autouse=True)
    def a_real_cache(self, app):
        """The suite runs with NullCache, under which `@cache.cached` stores nothing and these tests would prove
        nothing. It is put back afterwards, because the whole worker process shares the cache object.
        """
        from app import cache

        cache.init_app(app, config={'CACHE_TYPE': 'SimpleCache',
                                    'CACHE_DEFAULT_TIMEOUT': 600})
        cache.clear()
        yield
        cache.clear()
        cache.init_app(app, config={'CACHE_TYPE': 'NullCache', 'CACHE_NO_NULL_WARNING': True})

    @staticmethod
    def _set_privacy(site, private):
        """Change the setting and drop the memoized Site, so the next request sees it."""
        from app import cache
        from app.utils import get_site_as_dict

        site.private_instance = private
        db.session.commit()
        cache.delete_memoized(get_site_as_dict)

    @pytest.mark.parametrize('name', list(CACHED))
    def test_a_body_cached_while_public_is_not_replayed_once_private(self, app, seeded,
                                                                    name):
        url = self.CACHED[name]
        self._set_privacy(seeded.site, False)
        client = app.test_client()
        warmed = client.get(url)
        assert warmed.status_code == 200 and SECRET in warmed.get_data(as_text=True), \
            'the cache was not warmed, so this row would pass for the wrong reason'

        self._set_privacy(seeded.site, True)
        response = client.get(url)

        assert response.status_code == 404
        assert SECRET not in response.get_data(as_text=True)

    @pytest.mark.parametrize('name', list(CACHED))
    def test_nothing_is_cached_while_private_so_going_public_serves_at_once(self, app,
                                                                           seeded, name):
        """The refusal happens outside the cache, so no 404 is stored."""
        url = self.CACHED[name]
        self._set_privacy(seeded.site, True)
        client = app.test_client()
        assert client.get(url).status_code == 404

        self._set_privacy(seeded.site, False)
        response = client.get(url)

        assert response.status_code == 200
        assert SECRET in response.get_data(as_text=True)

    def test_a_privatised_instance_is_private_on_the_next_request(self, app, seeded):
        """Whether the instance is private is part of the domain's configuration, whose memo goes with the commit that
        changes it. So the memoized Site is deliberately not dropped here.
        """
        self._set_privacy(seeded.site, False)
        client = app.test_client()
        assert client.get('/community/general/feed').status_code == 200

        seeded.site.private_instance = True   # deliberately WITHOUT dropping the memo by hand
        db.session.commit()

        assert client.get('/tag/thetag/feed').status_code != 200


def test_the_guard_runs_before_any_lookup_or_rate_limit():
    """The order of the decorators, read from the source. After a lookup the check would tell a caller that a community
    exists, after `@cache.cached` it might never run, and after the limiter it would spend the caller's budget.
    """
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    decorated = [('app/community/routes.py', 'show_community_rss'),
                 ('app/user/routes.py', 'show_profile_rss'),
                 ('app/tag/routes.py', 'show_tag_rss'),
                 ('app/topic/routes.py', 'show_topic_rss'),
                 ('app/domain/routes.py', 'show_domain_rss'),
                 ('app/feed/routes.py', 'show_feed_rss')]

    for path, name in decorated:
        tree = ast.parse((root / path).read_text())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        names = []
        for d in fn.decorator_list:
            if isinstance(d, ast.Name):
                names.append(d.id)
            elif isinstance(d, ast.Call):
                f = d.func
                names.append(f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', ''))

        assert 'refuse_if_private_instance' in names, f'{path}:{name} is not guarded'
        assert names.index('refuse_if_private_instance') == 1, \
            f'{path}:{name} guards too late: {names}'
        if 'cached' in names:
            assert names.index('refuse_if_private_instance') < names.index('cached'), \
                f'{path}:{name} is cached above its guard: {names}'


def test_index_rss_still_checks_inline_and_says_why():
    """`index_rss` checks inside the function, which is safe only while its `@cache.cached` line stays commented out.
    This fails if the cache comes back without the check moving.
    """
    import pathlib

    source = (pathlib.Path(__file__).resolve().parent.parent
              / 'app' / 'main' / 'routes.py').read_text()
    head = source[source.index("def index_rss("):]
    head = head[:head.index('current_etag')]

    assert 'if login_required_here() and user is None:' in head
    assert "#@cache.cached(timeout=600, query_string=True)" in source
