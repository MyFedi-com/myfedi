"""The decorators in `app/utils.py` that can stop a request before the route runs. The tests of a refusal check that the
wrapped function did not run, since a decorator that lets everything through is a route with no gate.

Also `notify_admin`, the home and post keyword filters, the site's language, and the date arithmetic of a monthly
schedule.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import g

from app import cache, db
from app.models import Language, Notification, Site, User, utcnow
from app.utils import (days_to_add_for_next_month, notify_admin, site_language_code,
                       site_language_id, user_filters_home, user_filters_posts)
from tests.factories import grant_permission, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    return SimpleNamespace(app=app, site=site, baseline=api_baseline)


def signed_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


class TestTheDecoratorsThatRefuse:
    """Each decorator wraps a small function called inside a request context, not a route: Flask refuses new routes once
    the app has handled a request. The acting account is supplied by patching `current_user` in `app.utils`.
    """

    @staticmethod
    def _wrap(decorator):
        reached = []

        @decorator
        def view():
            reached.append(True)
            return 'through'

        return view, reached

    @staticmethod
    def _as(user):
        return patch('app.utils.current_user', user)

    def test_an_unverified_account_is_sent_to_the_validation_page(self, env):
        from app.utils import validation_required

        user = make_user(env.baseline.instance_local, 'unverified', local=True)
        user.verified = False
        db.session.commit()
        view, reached = self._wrap(validation_required)

        with env.app.test_request_context('/somewhere'), self._as(user):
            response = view()

        assert response.status_code == 302
        assert 'validation_required' in response.headers['Location']
        assert reached == []

    def test_a_verified_account_is_let_through(self, env):
        """The control for the refusal above."""
        from app.utils import validation_required

        user = make_user(env.baseline.instance_local, 'verified', local=True)
        user.verified = True
        db.session.commit()
        view, reached = self._wrap(validation_required)

        with env.app.test_request_context('/somewhere'), self._as(user):
            assert view() == 'through'

        assert reached == [True]

    def test_an_untrustworthy_account_is_refused(self, env):
        """An account with too little history could be a spammer."""
        from app.utils import trustworthy_account_required

        user = make_user(env.baseline.instance_local, 'brandnew', local=True)
        user.verified = True
        user.created = utcnow()
        user.attitude = -1
        db.session.commit()
        view, reached = self._wrap(trustworthy_account_required)

        with env.app.test_request_context('/somewhere'), self._as(user):
            response = view()

        assert response.status_code == 302
        assert 'not_trustworthy' in response.headers['Location']
        assert reached == []

    def test_a_young_account_is_refused(self, env):
        from app.utils import aged_account_required

        user = make_user(env.baseline.instance_local, 'young', local=True)
        user.verified = True
        user.created = utcnow()
        db.session.commit()
        view, reached = self._wrap(aged_account_required)

        with env.app.test_request_context('/somewhere'), self._as(user):
            response = view()

        assert response.status_code == 302
        assert 'not_trustworthy' in response.headers['Location']
        assert reached == []

    def test_an_older_account_is_let_through(self, env):
        from app.utils import aged_account_required

        user = make_user(env.baseline.instance_local, 'older', local=True)
        user.verified = True
        user.created = utcnow() - timedelta(days=7)
        db.session.commit()
        view, reached = self._wrap(aged_account_required)

        with env.app.test_request_context('/somewhere'), self._as(user):
            assert view() == 'through'

        assert reached == [True]

    def test_a_private_instance_refuses_a_stranger(self, env):
        from app.utils import login_required_if_private_instance

        env.site.private_instance = True
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context('/somewhere',
                                          headers={'Accept': 'text/html'}):
            response = view()

        assert response.status_code == 302
        assert 'login' in response.headers['Location']
        assert reached == []

    @pytest.mark.parametrize('path, expected', [('/c/news?sort=new', '/c/news?sort=new'), ('/', '/')])
    def test_a_stranger_is_sent_back_to_the_page_they_asked_for(self, env, path, expected):
        """Not to the page before it: that would nest the login URL in its own `next` on every click of the logo."""
        from app.utils import login_required_if_private_instance

        env.site.private_instance = True
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context(path, headers={
                'Accept': 'text/html', 'Referer': 'https://test.piefed.local/auth/login?next=/home'}):
            response = view()

        location = urlsplit(response.headers['Location'])
        assert location.path == '/auth/login'
        assert parse_qs(location.query) == {'next': [expected]}
        assert reached == []

    def test_a_strangers_post_goes_back_to_the_page_it_came_from(self, env):
        from app.utils import login_required_if_private_instance

        env.site.private_instance = True
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context('/post/1/vote', method='POST', headers={
                'Accept': 'text/html', 'Referer': 'https://test.piefed.local/post/1'}):
            response = view()

        assert parse_qs(urlsplit(response.headers['Location']).query) == {'next': ['https://test.piefed.local/post/1']}
        assert reached == []

    def test_a_private_instance_lets_an_account_through(self, env):
        from app.utils import login_required_if_private_instance

        env.site.private_instance = True
        db.session.commit()
        user = make_user(env.baseline.instance_local, 'amember', local=True)
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context('/somewhere',
                                          headers={'Accept': 'text/html'}), \
                self._as(user):
            assert view() == 'through'

        assert reached == [True]

    def test_a_peers_activitypub_request_is_never_gated(self, env):
        """Federation is not a browser session, so an instance's privacy setting does not apply."""
        from app.utils import login_required_if_private_instance

        env.site.private_instance = True
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context(
                '/somewhere', headers={'Accept': 'application/activity+json'}):
            assert view() == 'through'

        assert reached == [True]


class TestHowAnAdminHearsAboutSomething:
    """`notify_admin`."""

    def test_every_admin_gets_a_notification_and_a_badge(self, env):
        """An admin sees the badge, so the counter is checked as well as the row."""
        admin = make_user(env.baseline.instance_local, 'siteadmin', local=True)
        db.session.commit()
        g.admin_ids = [admin.id]
        before = admin.unread_notifications or 0

        from app.constants import NOTIF_REPORT

        notify_admin('Something happened', '/admin/something', admin.id, NOTIF_REPORT,
                     'a_subtype', {'gen': '0'})
        db.session.commit()

        notification = Notification.query.filter_by(user_id=admin.id).one()
        assert notification.title == 'Something happened'
        assert notification.url == '/admin/something'
        assert notification.subtype == 'a_subtype'
        assert notification.targets == {'gen': '0'}
        db.session.refresh(admin)
        assert admin.unread_notifications == before + 1

    def test_two_admins_both_hear(self, env):
        first = make_user(env.baseline.instance_local, 'admin_one', local=True)
        second = make_user(env.baseline.instance_local, 'admin_two', local=True)
        db.session.commit()
        g.admin_ids = [first.id, second.id]

        from app.constants import NOTIF_REPORT

        notify_admin('Something happened', '/admin/something', first.id, NOTIF_REPORT,
                     'a_subtype', {})
        db.session.commit()

        assert Notification.query.filter_by(user_id=first.id).count() == 1
        assert Notification.query.filter_by(user_id=second.id).count() == 1

    def test_an_instance_with_no_admins_notifies_nobody(self, env):
        g.admin_ids = []

        from app.constants import NOTIF_REPORT

        notify_admin('Something happened', '/admin/something', 1, NOTIF_REPORT,
                     'a_subtype', {})
        db.session.commit()

        assert Notification.query.count() == 0


class TestTheHomeAndPostFilters:
    """The home and post halves of the keyword filters; tests/test_coverage_tail_245.py covers replies. One filter can
    apply to some surfaces and not others.
    """

    @pytest.fixture
    def real_cache(self, app, monkeypatch):
        from cachelib import SimpleCache

        monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
        return cache

    def _filter(self, env, **fields):
        from app.models import Filter

        user = make_user(env.baseline.instance_local, f'filterer{len(fields)}', local=True)
        db.session.commit()
        row = Filter(title='Sport', user_id=user.id, keywords='football\ncricket',
                     **fields)
        db.session.add(row)
        db.session.commit()
        cache.delete_memoized(user_filters_home)
        cache.delete_memoized(user_filters_posts)
        return user

    def test_a_home_filter_is_returned_for_the_home_feed(self, env, real_cache):
        user = self._filter(env, filter_home=True, filter_posts=False)

        assert user_filters_home(user.id) == {'Sport': {'football', 'cricket'}}
        assert user_filters_posts(user.id) == {}

    def test_a_post_filter_is_returned_for_a_community(self, env, real_cache):
        user = self._filter(env, filter_home=False, filter_posts=True)

        assert user_filters_posts(user.id) == {'Sport': {'football', 'cricket'}}
        assert user_filters_home(user.id) == {}

    @pytest.mark.parametrize('which', [user_filters_home, user_filters_posts])
    def test_a_hide_completely_filter_goes_under_minus_one(self, env, real_cache, which):
        """The key tells the caller not to show the item at all, instead of hiding it with a warning. Each function has
        its own copy of this.
        """
        user = self._filter(env, filter_home=True, filter_posts=True, hide_type=1)

        assert which(user.id) == {'-1': {'football', 'cricket'}}


class TestTheSitesLanguage:
    """`site_language_id` and `site_language_code` for the current site."""

    def test_the_configured_language_is_reported(self, env):
        language = Language(code='fr', name='French')
        db.session.add(language)
        db.session.commit()
        env.site.language_id = language.id
        db.session.commit()

        assert site_language_id() == language.id
        assert site_language_code() == 'fr'

    def test_an_instance_with_no_language_falls_back_to_english(self, env):
        """The column can be empty when a post arrives without a language of its own. With no English row either there is
        no language to give.
        """
        env.site.language_id = None
        Language.query.filter_by(code='en').delete()
        db.session.add(Language(code='fr', name='French'))
        db.session.commit()
        assert site_language_id() is None

        english = Language(code='en', name='English')
        db.session.add(english)
        db.session.commit()
        assert site_language_id() == english.id


class TestSteppingToTheNextMonth:
    """How many days from this date to the same day next month."""

    def test_a_mid_month_date_steps_to_the_same_day(self, env):
        """It takes a datetime and compares dates: keeping the time would come out one day short."""
        from datetime import datetime

        start = datetime(2026, 1, 15, 12, 0)

        assert (start + timedelta(
            days=days_to_add_for_next_month(start))).date().isoformat() == '2026-02-15'

    def test_the_thirty_first_steps_into_a_shorter_month(self, env):
        """The answer has to land on a real date in February."""
        from datetime import datetime

        start = datetime(2026, 1, 31, 12, 0)
        target = (start + timedelta(days=days_to_add_for_next_month(start))).date()

        assert (target.year, target.month) == (2026, 2)

    def test_december_steps_into_the_next_year(self, env):
        from datetime import datetime

        start = datetime(2026, 12, 15, 12, 0)
        target = (start + timedelta(days=days_to_add_for_next_month(start))).date()

        assert (target.year, target.month, target.day) == (2027, 1, 15)


class TestTheContentWarningAndTheChallenge:
    """Two more gates, called the same way as in the class above."""

    @staticmethod
    def _wrap(decorator):
        reached = []

        @decorator
        def view():
            reached.append(True)
            return 'through'

        return view, reached

    def test_a_content_warning_intercepts_before_the_login_gate(self, env, monkeypatch):
        """The warning comes before the privacy check, so everybody sees it, accounts included."""
        from app.utils import login_required_if_private_instance

        monkeypatch.setitem(env.app.config, 'CONTENT_WARNING', 'be careful')
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context('/somewhere',
                                          headers={'Accept': 'text/html'}):
            response = view()

        assert response.status_code == 302
        assert 'content_warning' in response.headers['Location']
        assert reached == []

    def test_a_reader_who_has_acknowledged_it_is_let_through(self, env, monkeypatch):
        """The acknowledgement is a cookie, so it belongs to the browser, not to an account."""
        from app.utils import login_required_if_private_instance

        monkeypatch.setitem(env.app.config, 'CONTENT_WARNING', 'be careful')
        env.site.private_instance = False
        db.session.commit()
        view, reached = self._wrap(login_required_if_private_instance)

        with env.app.test_request_context('/somewhere',
                                          headers={'Accept': 'text/html',
                                                   'Cookie': 'warned=yes'}):
            answer = view()

        assert answer == 'through'
        assert reached == [True]

    def test_an_ordinary_browser_is_challenged(self, env, monkeypatch):
        """With `ANOOBIS` on, an anonymous visitor without a pass goes to a proof-of-work page, as a defence against
        scrapers.
        """
        from app.utils import check_anoobis

        monkeypatch.setitem(env.app.config, 'ANOOBIS', True)
        view, reached = self._wrap(check_anoobis)

        with env.app.test_request_context('/somewhere',
                                          headers={'User-Agent': 'Mozilla/5.0'}):
            response = view()

        assert response.status_code == 302
        assert 'anoobis' in response.headers['Location']
        assert reached == []

    def test_a_known_federation_agent_is_not_challenged(self, env, monkeypatch):
        """Other servers cannot solve a proof of work, so challenging them would break federation."""
        from app.utils import check_anoobis

        monkeypatch.setitem(env.app.config, 'ANOOBIS', True)
        view, reached = self._wrap(check_anoobis)

        with env.app.test_request_context(
                '/somewhere',
                headers={'User-Agent': 'Mastodon/4.2 (+https://peer.example)'}):
            answer = view()

        assert answer == 'through'
        assert reached == [True]

    def test_a_cookie_the_server_did_not_sign_is_challenged(self, env, monkeypatch):
        """Otherwise any client could skip the work by making up a value. tests/test_anoobis.py covers a signed pass."""
        from app.utils import check_anoobis

        monkeypatch.setitem(env.app.config, 'ANOOBIS', True)
        view, reached = self._wrap(check_anoobis)

        with env.app.test_request_context('/somewhere',
                                          headers={'User-Agent': 'Mozilla/5.0',
                                                   'Cookie': 'anoobis3=solved'}):
            response = view()

        assert response.status_code == 302
        assert reached == []


class TestTheLanguageOfAGivenSite:
    """The same readers when a site is passed in."""

    def test_a_site_passed_in_wins_over_the_request_one(self, env):
        """Celery tasks have no `g.site`, so they pass the site in."""
        english = Language.query.filter_by(code='en').first() or Language(code='en',
                                                                         name='English')
        french = Language(code='fr', name='French')
        db.session.add_all([english, french])
        db.session.commit()
        env.site.language_id = english.id
        db.session.commit()

        other = Site(name='Another Site', language_id=french.id)

        assert site_language_id(site=other) == french.id
        assert site_language_code(site=other) == 'fr'
