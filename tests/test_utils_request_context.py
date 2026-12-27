"""The helpers in app/utils.py that read the request (its referrer, cookies and User-Agent), the debug-mode guard, the
redirect a banned visitor gets, and the event sent when an account's unread count changes. `ip_address` is
covered in tests/test_client_ip.py.
"""
import json

import pytest
from sqlalchemy import text

from app.utils import (block_bots, compaction_level, debug_mode_only,
                       display_back_button, referrer, requestor_domain,
                       show_ban_message, user_cookie_banned)
import app.utils as app_utils
from app import db
from app.models import User
from tests.factories import make_instance, make_user


class TestRequestorDomain:
    """requestor_domain, which reads the domain from the User-Agent."""

    def test_domain_is_taken_from_a_bot_style_user_agent(self, app):
        ua = 'SomeCrawler/1.0 (+https://crawler.example/info)'
        with app.test_request_context(headers={'User-Agent': ua}):
            assert requestor_domain() == 'crawler.example'

    def test_a_user_agent_without_a_plus_yields_nothing(self, app):
        with app.test_request_context(headers={'User-Agent': 'Mozilla/5.0'}):
            assert requestor_domain() == ''

    def test_an_absent_user_agent_yields_nothing(self, app):
        with app.test_request_context():
            assert requestor_domain() == ''

    @pytest.mark.parametrize('ua', ['x (+https://[x)', 'x (+https://a.example:port/)', 'x (+https://%zz/)'])
    def test_a_claimed_url_furl_refuses_names_no_domain(self, app, ua):
        """The visitor writes the User-Agent, and furl raises ValueError on these. A claim with no readable host names
        no domain; an exception would be a 500 on every signed-fetch route.
        """
        with app.test_request_context(headers={'User-Agent': ua}):
            assert requestor_domain() is None


class TestReferrer:
    """`referrer()` reads three sources the visitor controls: ?next=, a posted `referrer` field and the Referer header.
    Its callers redirect to the answer, so each source must be a safe target; one that is not falls through to the
    next, and at last to the default.
    """

    def test_the_next_query_parameter_wins(self, app):
        with app.test_request_context('/?next=/somewhere'):
            assert referrer() == '/somewhere'

    def test_a_posted_referrer_field_is_next(self, app):
        with app.test_request_context('/', method='POST', data={'referrer': '/from-form'}):
            assert referrer() == '/from-form'

    def test_an_on_site_referer_header_is_used(self, app):
        with app.test_request_context('/', headers={'Referer': 'https://test.piefed.local/x'}):
            assert referrer() == 'https://test.piefed.local/x'

    def test_an_off_site_referer_header_is_ignored(self, app):
        with app.test_request_context('/', headers={'Referer': 'https://evil.example/x'}):
            assert referrer(default='/fallback') == '/fallback'


    def test_a_cross_origin_next_parameter_is_rejected(self, app):
        """The phishing vector: a link to this site that would send the visitor on to another."""
        with app.test_request_context('/?next=https://evil.example'):
            assert referrer(default='/fallback') == '/fallback'

    def test_a_same_origin_next_parameter_is_honoured(self, app):
        with app.test_request_context('/?next=https://test.piefed.local/x'):
            assert referrer(default='/fallback') == 'https://test.piefed.local/x'

    def test_a_cross_origin_posted_referrer_field_is_rejected(self, app):
        with app.test_request_context('/', method='POST',
                                      data={'referrer': 'https://evil.example/x'}):
            assert referrer(default='/fallback') == '/fallback'

    def test_a_same_origin_posted_referrer_field_is_honoured(self, app):
        with app.test_request_context('/', method='POST',
                                      data={'referrer': 'https://test.piefed.local/x'}):
            assert referrer(default='/fallback') == 'https://test.piefed.local/x'

    def test_a_referer_that_merely_mentions_the_server_name_is_rejected(self, app):
        """Our server name in the query string of another site's address does not make it our address."""
        with app.test_request_context(
                '/', headers={'Referer': 'https://evil.example/?x=test.piefed.local'}):
            assert referrer(default='/fallback') == '/fallback'

    def test_a_protocol_relative_next_parameter_is_rejected(self, app):
        with app.test_request_context('/?next=//evil.example/x'):
            assert referrer(default='/fallback') == '/fallback'


    def test_a_rejected_next_falls_through_to_the_form_field(self, app):
        with app.test_request_context('/?next=https://evil.example',
                                      method='POST', data={'referrer': '/from-form'}):
            assert referrer(default='/fallback') == '/from-form'

    def test_a_rejected_next_and_form_field_fall_through_to_the_header(self, app):
        with app.test_request_context('/?next=https://evil.example',
                                      method='POST',
                                      data={'referrer': 'https://also-evil.example/x'},
                                      headers={'Referer': 'https://test.piefed.local/x'}):
            assert referrer(default='/fallback') == 'https://test.piefed.local/x'

    def test_all_three_rejected_falls_through_to_the_default(self, app):
        with app.test_request_context('/?next=https://evil.example',
                                      method='POST',
                                      data={'referrer': '//evil.example/x'},
                                      headers={'Referer': 'https://evil.example/?x=test.piefed.local'}):
            assert referrer(default='/fallback') == '/fallback'

    def test_all_three_rejected_and_no_default_falls_through_to_the_index(self, app):
        with app.test_request_context('/?next=javascript:alert(1)'):
            assert referrer() == '/home'

    def test_the_default_is_used_when_nothing_else_matches(self, app):
        with app.test_request_context('/'):
            assert referrer(default='/fallback') == '/fallback'

    def test_the_index_is_the_final_fallback(self, app):
        with app.test_request_context('/'):
            assert referrer() == '/home'


class TestUserCookieBanned:
    """user_cookie_banned."""

    def test_the_ban_cookie_is_detected(self, app):
        with app.test_request_context('/', headers={'Cookie': 'sesion=17489047567495'}):
            assert user_cookie_banned() is True

    def test_no_cookie(self, app):
        with app.test_request_context('/'):
            assert user_cookie_banned() is False


class TestCompactionLevel:
    """The compaction level: the cookie, or the default without one."""

    def test_the_cookie_value_is_returned(self, app):
        with app.test_request_context('/', headers={'Cookie': 'compact_level=compact-max'}):
            assert compaction_level() == 'compact-max'

    def test_absent_cookie_returns_none_under_https(self, app):
        with app.test_request_context('/'):
            assert compaction_level() is None

    def test_absent_cookie_returns_the_compact_default_under_mixed_protocol(self, app):
        original = app.config['HTTP_PROTOCOL']
        app.config['HTTP_PROTOCOL'] = 'mixed'
        try:
            with app.test_request_context('/'):
                assert compaction_level() == 'compact-min compact-max'
        finally:
            app.config['HTTP_PROTOCOL'] = original


class TestDisplayBackButton:
    """Only iOS, coming from a page of ours, needs a back button."""

    def test_ios_with_an_on_site_referrer_shows_the_button(self, app):
        ua = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)'
        with app.test_request_context('/', headers={
                'User-Agent': ua, 'Referer': app.config['SERVER_URL'] + '/x'}):
            assert display_back_button() == 'display_back_button'

    def test_ios_with_an_off_site_referrer_does_not(self, app):
        ua = 'Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)'
        with app.test_request_context('/', headers={
                'User-Agent': ua, 'Referer': 'https://elsewhere.example/x'}):
            assert display_back_button() == ''

    def test_a_desktop_browser_never_shows_it(self, app):
        with app.test_request_context('/', headers={'User-Agent': 'Mozilla/5.0 (X11)'}):
            assert display_back_button() == ''


class TestBlockBots:
    """The block_bots decorator."""

    def test_a_human_reaches_the_view(self, app):
        decorated = block_bots(lambda: 'view ran')
        with app.test_request_context('/', headers={'User-Agent': 'Mozilla/5.0'}):
            assert decorated() == 'view ran'

    def test_a_bot_is_refused(self, app):
        decorated = block_bots(lambda: 'view ran')
        with app.test_request_context('/', headers={'User-Agent': 'Googlebot/2.1'}):
            with pytest.raises(Exception) as excinfo:
                decorated()
            assert '403' in str(excinfo.value)


class TestDebugModeOnly:
    """The debug_mode_only decorator."""

    def test_the_view_runs_in_debug_mode(self, app):
        decorated = debug_mode_only(lambda: 'view ran')
        original = app.debug
        app.debug = True
        try:
            with app.test_request_context('/'):
                assert decorated() == 'view ran'
        finally:
            app.debug = original

    def test_the_view_is_refused_in_production_mode(self, app):
        decorated = debug_mode_only(lambda: 'view ran')
        original = app.debug
        app.debug = False
        try:
            with app.test_request_context('/'):
                with pytest.raises(Exception) as excinfo:
                    decorated()
                assert '403' in str(excinfo.value)
        finally:
            app.debug = original


class TestShowBanMessage:
    """show_ban_message."""

    def test_redirects_to_the_index_and_sets_the_ban_cookie(self, app, db_session):
        """The cookie is how a ban outlasts signing out."""
        with app.test_request_context('/'):
            response = show_ban_message()

        assert response.status_code == 302
        assert 'sesion=' in response.headers.get('Set-Cookie', '')


class TestUnreadNotificationsListener:
    """A change of a user's unread count is published once it commits."""

    def test_setting_the_count_publishes_an_sse_event(self, app, db_session, redis_double):
        """Without NOTIF_SERVER set the listener returns early and sends nothing."""
        original = app.config['NOTIF_SERVER']
        app.config['NOTIF_SERVER'] = 'https://notif.example'
        try:
            instance = make_instance('test.instance.example')
            user = make_user(instance, 'notified', local=True)
            pubsub = redis_double.pubsub()
            pubsub.subscribe(f'notifications:{user.id}')
            pubsub.get_message(timeout=1)          # the subscribe confirmation

            user.unread_notifications = 5
            db.session.commit()

            message = pubsub.get_message(timeout=1)
            assert message is not None, 'no SSE event was published'
            # The count is left out: the page asks its own domain's server for the count it may show.
            assert json.loads(message['data']) == {'notifs_changed': True}
        finally:
            app.config['NOTIF_SERVER'] = original

    def test_setting_the_same_value_publishes_nothing(self, app, db_session, redis_double):
        """Saving an unchanged count must not wake every connected client."""
        original = app.config['NOTIF_SERVER']
        app.config['NOTIF_SERVER'] = 'https://notif.example'
        try:
            instance = make_instance('test.instance.example')
            user = make_user(instance, 'unchanged', local=True)
            user.unread_notifications = 5
            db.session.commit()  # its event goes out here, before the subscription
            pubsub = redis_double.pubsub()
            pubsub.subscribe(f'notifications:{user.id}')
            pubsub.get_message(timeout=1)

            user.unread_notifications = 5
            db.session.commit()

            assert pubsub.get_message(timeout=1) is None
        finally:
            app.config['NOTIF_SERVER'] = original

    @pytest.fixture
    def published(self, app, monkeypatch):
        """The events published, each with the count another connection reads at that moment, which is what the page's
        fetch of /notifications/unread_count would find.
        """
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notif.example')
        events = []

        def publish(key, value):
            with db.engine.connect() as connection:
                count = connection.execute(text('SELECT unread_notifications FROM "user" WHERE id::text = :id'),
                                           {'id': key.split(':')[1]}).scalar()
            events.append((key, json.loads(value), count))
        monkeypatch.setattr(app_utils, 'publish_sse_event', publish)
        return events

    def test_the_event_is_published_after_the_commit(self, app, db_session, published):
        """The event says only that the count changed, and the page then asks for it. Sent before the commit, it would
        let the page read the old count and keep it until the next event.
        """
        user = make_user(make_instance('test.instance.example'), 'notified', local=True)
        user.unread_notifications = 5
        user.unread_notifications = 6   # one event per account and commit
        db.session.flush()
        assert published == []
        db.session.commit()
        assert published == [(f'notifications:{user.id}', {'notifs_changed': True}, 6)]

    def test_a_rolled_back_change_is_not_published(self, app, db_session, published):
        user = make_user(make_instance('test.instance.example'), 'notified', local=True)
        user.unread_notifications = 5
        db.session.rollback()
        db.session.commit()
        assert published == []

    def test_an_account_in_no_session_is_published_at_once(self, app, db_session, published):
        user = User(user_name='loose')
        user.unread_notifications = 5
        assert published == [('notifications:None', {'notifs_changed': True}, None)]

    def test_an_account_taken_out_of_the_session_before_the_commit_is_not_published(self, app, db_session,
                                                                                      published):
        user = User(user_name='pending')
        db.session.add(user)
        user.unread_notifications = 5
        db.session.expunge(user)
        db.session.commit()
        assert published == []

    def test_a_redis_failure_while_publishing_is_logged_and_swallowed(self, app, db_session, monkeypatch, caplog):
        """The data is already committed. An error would make the caller retry and write it twice."""
        monkeypatch.setitem(app.config, 'NOTIF_SERVER', 'https://notif.example')

        def broken(key, value):
            raise ConnectionError('redis is down')
        monkeypatch.setattr(app_utils, 'publish_sse_event', broken)
        user = make_user(make_instance('test.instance.example'), 'notified', local=True)
        user.unread_notifications = 5
        with caplog.at_level('WARNING', logger=app_utils.logger.name):
            db.session.commit()
        assert [record.levelname for record in caplog.records if 'redis is down' in record.getMessage()] == ['WARNING']
        assert not db.session().in_transaction()
        assert db.session.execute(text('SELECT unread_notifications FROM "user" WHERE id = :id'),
                                  {'id': user.id}).scalar() == 5

    def test_a_savepoint_released_publishes_nothing_until_the_outer_commit(self, app, db_session, published):
        user = make_user(make_instance('test.instance.example'), 'notified', local=True)
        db.session.commit()
        published.clear()
        user.unread_notifications = 5
        with db.session.begin_nested():
            user.unread_notifications = 6
        assert published == []
        db.session.commit()
        assert published == [(f'notifications:{user.id}', {'notifs_changed': True}, 6)]

    def test_a_savepoint_rolled_back_keeps_the_outer_transactions_events(self, app, db_session, published):
        user = make_user(make_instance('test.instance.example'), 'notified', local=True)
        db.session.commit()
        published.clear()
        user.unread_notifications = 5
        savepoint = db.session.begin_nested()
        savepoint.rollback()
        db.session.commit()
        assert published == [(f'notifications:{user.id}', {'notifs_changed': True}, 5)]
