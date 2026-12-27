"""`app.utils.back` and the routes that end with it. `back(default)` sends a user to the page they came from. It answers
`default` when there is no Referer, when the Referer is the URL being requested (a redirect loop), and when
`is_safe_redirect_target` refuses it (tests/test_safe_redirect_target.py).
"""

import pytest
from flask import request, session
from flask_wtf.csrf import generate_csrf

from app import db
from app.models import Feed, Site
from app.utils import back
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def csrf(app, client):
    """Put a CSRF token in the client's session and return it. app.utils.login_required calls flask_wtf's validate_csrf
    itself on every POST, whatever WTF_CSRF_ENABLED says.
    """
    with app.test_request_context():
        token = generate_csrf()
        raw = session['csrf_token']
    with client.session_transaction() as sess:
        sess['csrf_token'] = raw
    return token


def url_of(app, path):
    """The absolute URL the test client will report as request.url for `path`."""
    with app.test_request_context(path):
        return request.url


def make_feed(user, name='a-feed'):
    feed = Feed(user_id=user.id, title=name, name=name, machine_name=name,
                num_communities=0, public=False, is_instance_feed=False,
                instance_id=1, ap_profile_id=f'https://test.piefed.local/f/{name}')
    db.session.add(feed)
    db.session.commit()
    return feed


class TestBack:
    """The function itself."""
    def test_the_referrer_is_where_the_user_goes(self, app):
        with app.test_request_context('/here'):
            response = back('/fallback')
        assert response.status_code == 302
        assert response.headers['Location'] == '/fallback'

    def test_an_off_page_referrer_is_followed(self, app):
        with app.test_request_context('/here', headers={'Referer': '/there'}):
            response = back('/fallback')
        assert response.headers['Location'] == '/there'

    def test_a_referrer_equal_to_the_current_url_falls_back(self, app):
        with app.test_request_context('/here') as ctx:
            with app.test_request_context('/here', headers={'Referer': ctx.request.url}):
                response = back('/fallback')
        assert response.headers['Location'] == '/fallback'

    def test_an_empty_referer_header_falls_back(self, app):
        with app.test_request_context('/here', headers={'Referer': ''}):
            response = back('/fallback')
        assert response.headers['Location'] == '/fallback'

    def test_an_off_site_referrer_falls_back(self, app):
        """Following any Referer would make every caller an open redirect."""
        with app.test_request_context('/here', headers={'Referer': 'https://evil.example/x'}):
            response = back('/fallback')
        assert response.headers['Location'] == '/fallback'

    def test_a_substring_lookalike_referrer_falls_back(self, app):
        with app.test_request_context(
                '/here', headers={'Referer': 'https://evil.example/?x=test.piefed.local'}):
            response = back('/fallback')
        assert response.headers['Location'] == '/fallback'

    def test_a_protocol_relative_referrer_falls_back(self, app):
        with app.test_request_context('/here', headers={'Referer': '//evil.example/x'}):
            response = back('/fallback')
        assert response.headers['Location'] == '/fallback'

    def test_an_on_site_absolute_referrer_is_followed(self, app):
        with app.test_request_context(
                '/here', headers={'Referer': 'https://test.piefed.local/there'}):
            response = back('/fallback')
        assert response.headers['Location'] == 'https://test.piefed.local/there'


class TestFeedDeleteRedirect:
    """feed_delete. The feed is private and has no communities, so nothing is federated and only the redirect is left to
    test.
    """

    def _delete(self, app, client, feed, headers=None):
        token = csrf(app, client)
        return client.post(f'/feed/{feed.id}/delete',
                           data={'csrf_token': token},
                           headers=headers or {})

    def test_the_user_goes_back_to_the_page_they_came_from(self, app, db_session):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-owner', local=True)
        feed = make_feed(user)
        with app.test_client() as client:
            login(client, user)
            response = self._delete(app, client, feed,
                                    headers={'Referer': 'https://test.piefed.local/f/somewhere'})
        assert response.status_code == 302
        assert response.headers['Location'] == 'https://test.piefed.local/f/somewhere'
        assert db.session.get(Feed, feed.id) is None

    def test_without_a_referrer_the_index_is_used(self, app, db_session):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-owner', local=True)
        feed = make_feed(user)
        with app.test_client() as client:
            login(client, user)
            response = self._delete(app, client, feed)
        assert response.headers['Location'] == '/home'

    def test_a_referrer_equal_to_the_request_url_falls_back_to_the_index(self, app, db_session):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-owner', local=True)
        feed = make_feed(user)
        same = url_of(app, f'/feed/{feed.id}/delete')
        with app.test_client() as client:
            login(client, user)
            response = self._delete(app, client, feed, headers={'Referer': same})
        assert response.headers['Location'] == '/home'


class TestFeedAddCommunityRedirect:
    """feed_add_community, which changes state, so it takes a POST with a CSRF token only."""

    def _setup(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-owner', local=True)
        user.feed_auto_follow = False  # keep the route off the subscribe path
        db.session.commit()
        feed = make_feed(user)
        community = make_community('added-community')
        return user, feed, community

    def _add(self, client, user, feed, community, headers=None):
        token = csrf(client.application, client)
        return client.post('/feed/add_community',
                           data={'csrf_token': token, 'new_feed_id': feed.id,
                                 'current_feed_id': 0, 'community_id': community.id},
                           headers=headers or {})

    def test_a_get_is_refused(self, app, db_session):
        """A GET would let any page make a signed-in user add a community to their own feed."""
        user, feed, community = self._setup()
        with app.test_client() as client:
            login(client, user)
            response = client.get(f'/feed/add_community?new_feed_id={feed.id}'
                                  f'&current_feed_id=0&community_id={community.id}')
        assert response.status_code == 405
        assert db.session.get(Feed, feed.id).num_communities == 0

    def test_a_post_without_a_csrf_token_is_refused(self, app, db_session):
        user, feed, community = self._setup()
        with app.test_client() as client:
            login(client, user)
            response = client.post('/feed/add_community',
                                   data={'new_feed_id': feed.id, 'current_feed_id': 0,
                                         'community_id': community.id})
        assert response.status_code == 400
        assert db.session.get(Feed, feed.id).num_communities == 0

    def test_the_user_goes_back_to_the_page_they_came_from(self, app, db_session):
        user, feed, community = self._setup()
        with app.test_client() as client:
            login(client, user)
            response = self._add(client, user, feed, community,
                                 headers={'Referer': 'https://test.piefed.local/f/somewhere'})
        assert response.status_code == 302
        assert response.headers['Location'] == 'https://test.piefed.local/f/somewhere'
        assert db.session.get(Feed, feed.id).num_communities == 1

    def test_without_a_referrer_the_index_is_used(self, app, db_session):
        user, feed, community = self._setup()
        with app.test_client() as client:
            login(client, user)
            response = self._add(client, user, feed, community)
        assert response.headers['Location'] == '/home'

    def test_a_referrer_equal_to_the_request_url_falls_back_to_the_index(self, app, db_session):
        user, feed, community = self._setup()
        same = url_of(app, '/feed/add_community')
        with app.test_client() as client:
            login(client, user)
            response = self._add(client, user, feed, community, headers={'Referer': same})
        assert response.headers['Location'] == '/home'


SELF = object()


class BackSiteContract:
    """What every route that ends with back() does with a Referer. A subclass supplies the request."""

    #: set by prepare()
    expected_default = None
    #: 'post' for a POST-only site, which also needs the CSRF token
    method = 'get'

    def prepare(self):
        """Create the rows, set `self.expected_default`, and return (path, user or None)."""
        raise NotImplementedError

    def _run(self, app, referer):
        """Send the request with `referer`: a URL, None for no header, or SELF for the URL of the request."""
        path, user = self.prepare()
        headers = {}
        if referer is SELF:
            headers['Referer'] = url_of(app, path)
        elif referer is not None:
            headers['Referer'] = referer
        with app.test_client() as client:
            if user is not None:
                login(client, user)
            if self.method == 'post':
                return client.post(path, data={'csrf_token': csrf(app, client)}, headers=headers)
            return client.get(path, headers=headers)

    def test_a_same_site_referrer_is_followed(self, app, db_session, site):
        response = self._run(app, 'https://test.piefed.local/came-from')
        assert response.status_code == 302
        assert response.headers['Location'] == 'https://test.piefed.local/came-from'

    def test_a_relative_referrer_is_followed(self, app, db_session, site):
        response = self._run(app, '/came-from')
        assert response.headers['Location'] == '/came-from'

    def test_an_off_site_referrer_goes_to_the_default(self, app, db_session, site):
        response = self._run(app, 'https://evil.example/x')
        assert response.headers['Location'] == self.expected_default

    def test_a_substring_lookalike_referrer_goes_to_the_default(self, app, db_session, site):
        response = self._run(app, 'https://evil.example/?x=test.piefed.local')
        assert response.headers['Location'] == self.expected_default

    def test_a_protocol_relative_referrer_goes_to_the_default(self, app, db_session, site):
        response = self._run(app, '//evil.example/x')
        assert response.headers['Location'] == self.expected_default

    def test_no_referrer_goes_to_the_default(self, app, db_session, site):
        response = self._run(app, None)
        assert response.headers['Location'] == self.expected_default

    def test_an_empty_referer_header_goes_to_the_default(self, app, db_session, site):
        """An empty string is not None, and following it would be `redirect('')`."""
        response = self._run(app, '')
        assert response.headers['Location'] == self.expected_default

    def test_a_referrer_equal_to_the_request_url_goes_to_the_default(self, app, db_session, site):
        response = self._run(app, SELF)
        assert response.headers['Location'] == self.expected_default


def open_registration():
    """approval_required redirects a user without keys while the site is 'Closed', its default, before the routes below
    get to answer.
    """
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()


class TestCommunitySubscribe(BackSiteContract):
    """The subscribe route of app/community/routes.py."""

    def prepare(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'joiner', local=True)
        open_registration()
        community = make_community('joinable')
        self.expected_default = '/c/joinable'
        return f'/community/{community.name}/subscribe', user

    method = 'post'


class TestCommunityUnsubscribe(BackSiteContract):
    """The unsubscribe route of app/community/routes.py, as its form posts to it without JavaScript."""

    method = 'post'

    def prepare(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'leaver', local=True)
        community = make_community('leavable')
        self.expected_default = '/c/leavable'
        return f'/community/{community.name}/unsubscribe', user


class TestCommunityLookupRemote(BackSiteContract):
    """The lookup route of app/community/routes.py, for a logged-out visitor."""

    def prepare(self):
        self.expected_default = '/'
        return '/community/lookup/somewhere/remote.example', None


class TestFeedSubscribe(BackSiteContract):
    """The subscribe route of app/feed/routes.py."""

    method = 'post'

    def prepare(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-joiner', local=True)
        user.feed_auto_follow = False
        db.session.commit()
        open_registration()
        feed = make_feed(user, 'joinable-feed')
        self.expected_default = '/f/joinable-feed'
        return f'/feed/{feed.name}/subscribe', user


class TestFeedUnsubscribe(BackSiteContract):
    """The feed_unsubscribe route of app/feed/routes.py."""

    method = 'post'

    def prepare(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'feed-leaver', local=True)
        feed = make_feed(user, 'leavable-feed')
        self.expected_default = '/f/leavable-feed'
        return f'/feed/{feed.name}/unsubscribe', user


class TestFeedLookupRemote(BackSiteContract):
    """The lookup route of app/feed/routes.py, for a logged-out visitor."""

    def prepare(self):
        self.expected_default = '/'
        return '/feed/lookup/somewhere/remote.example', None


class TestUserLookupNotRetrieved(BackSiteContract):
    """The lookup route of app/user/routes.py, when the person can't be fetched: the tests block outbound HTTP."""

    def prepare(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'searcher', local=True)
        self.expected_default = '/'
        return '/user/lookup/nobody/remote.example', user


class TestUserLookupAnonymous(BackSiteContract):
    """The lookup route of app/user/routes.py, for a logged-out visitor."""

    def prepare(self):
        self.expected_default = '/'
        return '/user/lookup/nobody/remote.example', None


class TestReferrerDefaultIsNotAnEscapeHatch:
    """`referrer()` reads the posted `referrer` field itself, and checks it. A route that also passes that field as the
    default would bring the same value back unchecked. Tested on instance_add_people; post_reply_reminder is written the
    same way.
    """

    def _post(self, app, client, referrer_field):
        token = csrf(app, client)
        return client.post('/instance/add_people',
                           data={'csrf_token': token, 'people': '',
                                 'referrer': referrer_field, 'submit': 'Add people'})

    def _user(self):
        instance = make_instance('test.piefed.local', software='piefed')
        user = make_user(instance, 'adder', local=True)
        open_registration()
        return user

    def test_a_cross_origin_referrer_field_does_not_come_back_as_the_default(self, app, db_session, site):
        user = self._user()
        with app.test_client() as client:
            login(client, user)
            response = self._post(app, client, 'https://evil.example/phish')
        assert response.status_code == 302
        assert response.headers['Location'] == '/home'

    def test_a_same_origin_referrer_field_is_still_honoured(self, app, db_session, site):
        user = self._user()
        with app.test_client() as client:
            login(client, user)
            response = self._post(app, client, 'https://test.piefed.local/instance/x')
        assert response.headers['Location'] == 'https://test.piefed.local/instance/x'
