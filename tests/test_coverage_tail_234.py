"""Endpoints of app/activitypub/routes.py: who may make this server look up a remote account, a user's outbox, a
community this instance does not have, inbox bodies that cannot be read, /testredis, and how webfinger identifies its
caller.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from werkzeug.exceptions import NotFound

import pytest
from flask import g
from flask_login import login_user

from app import db
from app.models import Site, User
from tests.factories import make_community, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline,
                           client=app.test_client())


def signed_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


AP_HEADERS = {'Accept': 'application/activity+json'}
BROWSER_HEADERS = {'Accept': 'text/html,application/xhtml+xml'}


class TestWhoMayMakeThisServerFetchAnother:
    """`/u/<actor>` for an unknown account looks the name up on the host it names. A stranger must not choose which
    host this server connects to, so the reader must be signed in, and the request must not be an ActivityPub one.
    """

    @staticmethod
    def _caller(env):
        """A real signed-in account."""
        caller = make_user(env.baseline.instance_local, 'apcaller', local=True)
        db.session.commit()
        return caller

    def _search(self, actor):
        from app.activitypub.routes import resolve_remote_handle

        return resolve_remote_handle(actor)

    def test_an_anonymous_caller_is_refused(self, env):
        # an HTML Accept header: a request without one looks like a peer's, and the other refusal would answer
        with env.app.test_request_context('/u/someone@remote.example',
                                          headers=BROWSER_HEADERS):
            with patch('app.activitypub.routes.search_for_user') as search:
                assert self._search('someone@remote.example') is None

        assert search.call_count == 0

    def test_an_activitypub_request_is_refused(self, env):
        """Otherwise a peer asking about a third server's account would use this one as a proxy."""
        with env.app.test_request_context('/u/someone@remote.example',
                                          headers=AP_HEADERS):
            login_user(self._caller(env))
            with patch('app.activitypub.routes.search_for_user') as search:
                assert self._search('someone@remote.example') is None

        assert search.call_count == 0

    def test_a_local_name_is_refused_before_anything_else(self, env):
        """A name without an "@" may be an ATProto handle, but never a fediverse account to search for. The caller is
        signed in, so that the refusal of anonymous readers cannot answer instead.
        """
        with env.app.test_request_context('/u/someone', headers=BROWSER_HEADERS):
            login_user(self._caller(env))
            with patch('app.activitypub.routes.search_for_user') as search:
                assert self._search('someone') is None

        assert search.call_count == 0

    def test_a_signed_in_browser_request_does_fetch(self, env):
        """Without this, a function that never fetched would pass the tests above."""
        found = object()

        with env.app.test_request_context('/u/someone@remote.example',
                                          headers=BROWSER_HEADERS):
            login_user(self._caller(env))
            with patch('app.activitypub.routes.search_for_user',
                       return_value=found) as search:
                assert self._search('someone@remote.example') is found

        assert search.call_count == 1

    def test_a_refusal_from_the_search_is_swallowed(self, env):
        """`search_for_user` raises for a banned instance. The page's own 404 is the right answer, not a 500."""
        with env.app.test_request_context('/u/someone@banned.example',
                                          headers=BROWSER_HEADERS):
            login_user(self._caller(env))
            with patch('app.activitypub.routes.search_for_user',
                       side_effect=Exception('instance is banned')):
                assert self._search('someone@banned.example') is None


class TestTheUserOutbox:
    """The outbox lists the user's public posts and comments. An unknown name is a 404, as `/u/<name>` already answers.
    """

    def test_it_answers_an_empty_ordered_collection(self, env):
        author = make_user(env.baseline.instance_local, 'outboxowner', local=True)
        db.session.commit()

        response = env.client.get(f'/u/{author.user_name}/outbox', headers={'Accept': 'application/activity+json'})

        assert response.status_code == 200
        body = response.get_json()
        assert body['type'] == 'OrderedCollection'
        assert body['totalItems'] == 0
        assert body['orderedItems'] == []

    def test_it_is_served_as_activitypub_and_varies_on_accept(self, env):
        """`Vary: Accept` stops a cache from giving a peer the HTML answer."""
        make_user(env.baseline.instance_local, 'anybody', local=True)
        db.session.commit()

        response = env.client.get('/u/anybody/outbox', headers={'Accept': 'application/activity+json'})

        assert response.content_type == 'application/activity+json'
        # Whole entries are compared: Flask adds Accept-Encoding to Vary, so a substring would match without this
        # header.
        assert 'Accept' in [part.strip()
                            for part in response.headers['Vary'].split(',')]
        assert response.headers['Cache-Control'] == 'public, max-age=60'

    def test_an_unknown_actor_is_404(self, env):
        response = env.client.get('/u/nobody-at-all/outbox', headers={'Accept': 'application/activity+json'})

        assert response.status_code == 404


class TestACommunityThisInstanceDoesNotHave:

    def test_a_signed_in_viewer_is_sent_to_the_remote_lookup(self, env):
        reader = make_user(env.baseline.instance_local, 'seeker', local=True)
        reader.verified = True
        db.session.commit()

        response = signed_in_client(env.app, reader).get('/c/elsewhere@peer.example')

        assert response.status_code == 302
        # each half of the handle has its own place in the address
        assert response.headers['Location'].endswith(
            '/community/lookup/elsewhere/peer.example')

    def test_a_signed_in_viewer_asking_for_a_bare_name_is_offered_the_add_form(self, env):
        """With no "@" there is no host to look the community up on."""
        reader = make_user(env.baseline.instance_local, 'seeker', local=True)
        reader.verified = True
        db.session.commit()

        response = signed_in_client(env.app, reader).get('/c/nosuchcommunity')

        assert response.status_code == 302

    def test_an_anonymous_viewer_gets_a_404(self, env):
        """A stranger is not offered a lookup that would make this server fetch a host they named."""
        response = env.client.get('/c/elsewhere@peer.example')

        assert response.status_code == 404

    def test_a_peer_asking_for_json_is_refused(self, env):
        """A handle with an "@" is refused earlier, by the route's own validation, so only the bare name's code is
        fixed.
        """
        with_host = env.client.get('/c/elsewhere@peer.example', headers=AP_HEADERS)
        bare = env.client.get('/c/nosuchcommunity', headers=AP_HEADERS)

        assert with_host.status_code >= 400
        assert bare.status_code == 404

    def test_the_subscribe_intent_redirects_to_the_community(self, env):
        """A FEP-3b86 activity intent: an address on the reader's own instance that starts a subscription."""
        community = make_community('intentland')
        db.session.commit()

        response = env.client.get(f'/c/{community.name}/subscribe')

        assert response.status_code == 302
        # The community's page, where the reader confirms with Join: subscribing itself takes a POST.
        assert response.headers['Location'] == f'/c/{community.name}'


class TestABodyTheInboxCannotRead:
    """Each answers 400 and logs one line. Raising instead would let any peer fill the error log."""

    def test_a_body_that_is_not_json_is_refused(self, env):
        response = env.client.post('/inbox', data='not json at all',
                                   content_type='application/activity+json')

        assert response.status_code == 400

    def test_an_empty_body_is_refused(self, env):
        """The body is JSON, but it is null."""
        response = env.client.post('/inbox', data='null',
                                   content_type='application/activity+json')

        assert response.status_code == 400

    def test_a_peer_that_disconnects_mid_body_is_refused(self, env):
        """werkzeug raises BlockingIOError, which is not a BadRequest, when the client stops sending partway."""
        with patch('flask.Request.get_json',
                   side_effect=BlockingIOError('client went away')):
            response = env.client.post('/inbox', data='{}',
                                       content_type='application/activity+json')

        assert response.status_code == 400
        assert response.get_data(as_text=True) == ''


class TestTheRedisProbe:
    """A probe for operators: a failure is reported as text, not as a traceback. Only an admin gets an answer, because
    it says how the server is doing and writes to Redis.
    """

    @staticmethod
    def _admin(env):
        return signed_in_client(env.app, db.session.get(User, 1))

    def test_a_signed_out_visitor_is_sent_to_the_login_page(self, env):
        with patch('app.activitypub.routes.get_redis_connection') as redis:
            response = env.client.get('/testredis')

        assert response.status_code == 302 and '/auth/login' in response.headers['Location']
        redis.assert_not_called()

    def test_a_member_who_is_no_admin_is_refused(self, env):
        member = make_user(env.baseline.instance_local, 'plainmember', local=True)
        db.session.commit()
        with patch('app.activitypub.routes.get_redis_connection') as redis:
            response = signed_in_client(env.app, member).get('/testredis')

        assert response.status_code == 302 and '/auth/permission_denied' in response.headers['Location']
        redis.assert_not_called()

    def test_it_reports_ok_when_redis_answers(self, env):
        response = self._admin(env).get('/testredis')

        assert response.status_code == 200
        assert response.get_data(as_text=True) == 'Redis: OK'

    def test_it_reports_failure_when_the_key_does_not_come_back(self, env):
        """Redis accepts the write and gives nothing back."""
        class Forgetful:
            def set(self, *args, **kwargs):
                return True

            def get(self, *args, **kwargs):
                return None

        with patch('app.activitypub.routes.get_redis_connection',
                   return_value=Forgetful()):
            response = self._admin(env).get('/testredis')

        assert response.get_data(as_text=True) == 'Redis: FAIL'

    def test_over_the_onion_it_asks_the_onions_own_store(self, env):
        """Nothing an onion request does is written to the main Redis."""
        store = MagicMock()
        with patch('app.activitypub.routes.is_onion_request', return_value=True), \
                patch('app.extensions.onion_redis_client', store), \
                patch('app.activitypub.routes.get_redis_connection') as main:
            response = self._admin(env).get('/testredis')

        assert response.get_data(as_text=True) == 'Redis: OK'
        store.set.assert_called_once_with('cowbell', '1', ex=600)
        main.assert_not_called()


class TestWebfingerIdentifiesItsCaller:
    """A peer names its host in its User-Agent (`Lemmy/1.0; +https://peer.example`). Webfinger checks it against the
    allowlist or the blocklist before it says anything about a local account.
    """

    PEER_UA = 'Lemmy/0.19.3; +https://peer.example'

    def test_a_named_peer_is_still_answered_when_it_is_not_banned(self, env):
        author = make_user(env.baseline.instance_local, 'fingered', local=True)
        db.session.commit()

        response = env.client.get(
            f'/.well-known/webfinger?resource=acct:{author.user_name}@'
            f"{env.app.config['SERVER_NAME']}",
            headers={'User-Agent': self.PEER_UA})

        assert response.status_code == 200

    def test_the_site_row_is_fetched_when_the_request_context_has_none(self, env):
        """The allowlist check needs `g.site`, so webfinger fetches it when it is missing. A test client always runs
        before_request, which sets it, so the view is called directly with `g.site` deleted.
        """
        from app.activitypub.routes import webfinger

        with env.app.test_request_context(
                '/.well-known/webfinger?resource=acct:nobody@example.com',
                headers={'User-Agent': self.PEER_UA}):
            del g.site
            assert not hasattr(g, 'site')

            # The account is unknown, so the view answers 404. It gets that far only with g.site set.
            with pytest.raises(NotFound):
                webfinger()

            assert g.site is not None
        g.site = env.site

    def test_a_request_with_no_peer_in_its_user_agent_skips_the_check(self, env):
        """A browser names no host in its User-Agent, and webfinger is public."""
        author = make_user(env.baseline.instance_local, 'fingered', local=True)
        db.session.commit()

        response = env.client.get(
            f'/.well-known/webfinger?resource=acct:{author.user_name}@'
            f"{env.app.config['SERVER_NAME']}",
            headers={'User-Agent': 'Mozilla/5.0'})

        assert response.status_code == 200

    def test_a_request_with_no_resource_is_a_400(self, env):
        response = env.client.get('/.well-known/webfinger')

        assert response.status_code == 400
