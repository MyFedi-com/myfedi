"""The optional fields of two API views in app/api/alpha/views.py: an event in `post_view`, and an application to join
in `registration_view`. A field that is set is served with its own value, and one that is not is left out rather than
served as null. An event fee of 0 counts as not set.
"""
import os
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.constants import POST_TYPE_EVENT
from app.models import Event, Site, User, UserRegistration, utcnow
from tests.factories import make_community, make_community_member, make_post, make_user


@pytest.fixture
def env(app, api_baseline):
    g.site = db.session.get(Site, 1)
    # post_view reads g.admin_ids through the user view, and before_request, which sets it, does not run for a direct
    # call
    g.admin_ids = []
    community = make_community('probeland')
    author = make_user(None, 'viewauthor', local=True)
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/v/1')
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author, post=post)


class TestAnEventInThePostView:
    """Each field is checked by value, so a view that copied the wrong column into it would fail."""

    @pytest.fixture
    def event_post(self, env):
        env.post.type = POST_TYPE_EVENT
        event = Event(post_id=env.post.id,
                      start=utcnow(), end=utcnow(),
                      timezone='Europe/London', online=True,
                      online_link='https://meet.example/room',
                      external_participation_url='https://tickets.example/e/1',
                      buy_tickets_link='http://shop.example/t/1',
                      event_fee_currency='GBP', event_fee_amount=12.5,
                      location={'address': '1 Street', 'city': 'Town'})
        db.session.add(event)
        db.session.commit()
        return env

    def _view(self, env):
        from app.api.alpha.views import post_view

        return post_view(env.post, variant=2, user_id=env.author.id)['post']['event']

    def test_every_optional_field_is_served_with_its_own_value(self, event_post):
        view = self._view(event_post)

        assert view['online_link'] == 'https://meet.example/room'
        assert view['external_participation_url'] == 'https://tickets.example/e/1'
        assert view['buy_tickets_link'] == 'http://shop.example/t/1'
        assert view['event_fee_currency'] == 'GBP'
        assert view['event_fee_amount'] == 12.5
        assert view['location'] == {'address': '1 Street', 'city': 'Town'}

    def test_an_end_time_is_served_as_an_iso_string_with_a_z(self, event_post):
        view = self._view(event_post)

        assert view['end'].endswith('Z')
        assert 'T' in view['end']

    def test_an_event_with_none_of_them_omits_all_six(self, env):
        """Clients expect the keys to be missing, not null."""
        env.post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=env.post.id, start=utcnow(), timezone='UTC'))
        db.session.commit()

        view = self._view(env)

        for field in ['end', 'online_link', 'external_participation_url',
                      'buy_tickets_link', 'event_fee_currency', 'event_fee_amount',
                      'location']:
            assert field not in view, field

    def test_a_zero_fee_is_omitted_which_is_what_the_truthiness_test_means(self, env):
        """The view tests the fee for truth, so a fee of 0 is left out like no fee. Both mean "free" to a client."""
        env.post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=env.post.id, start=utcnow(), timezone='UTC',
                             event_fee_amount=0, event_fee_currency='GBP'))
        db.session.commit()

        view = self._view(env)

        assert 'event_fee_amount' not in view
        assert view['event_fee_currency'] == 'GBP'


class TestARegistrationView:
    @pytest.fixture
    def applicant(self, env):
        user = make_user(None, 'applicant', local=True)
        user.email = 'someone@throwaway.example'
        user.ip_address = '203.0.113.4'
        user.ip_address_country = 'GB'
        user.referrer = 'https://somewhere.example/invite'
        db.session.commit()
        return user

    def _view(self, registration):
        from app.api.alpha.views import registration_view

        return registration_view(registration)

    def test_the_optional_fields_are_served_when_they_are_set(self, env, applicant):
        registration = UserRegistration(user_id=applicant.id, answer='because',
                                        status=0)
        db.session.add(registration)
        db.session.commit()

        view = self._view(registration)

        assert view['country_code'] == 'GB'
        assert view['referrer'] == 'https://somewhere.example/invite'
        assert view['ip_address'] == '203.0.113.4'
        assert view['status'] == 'awaiting review'

    def test_an_approved_registration_carries_who_approved_it_and_when(self, env,
                                                                      applicant):
        approver = make_user(None, 'approver', local=True)
        db.session.commit()
        registration = UserRegistration(user_id=applicant.id, answer='because',
                                        status=1, approved_by=approver.id,
                                        approved_at=utcnow())
        db.session.add(registration)
        db.session.commit()

        view = self._view(registration)

        assert view['status'] == 'approved'
        # user_view's variant 1 is a flat person dict, without the {'person': ...} envelope of the list views
        assert view['approved_by']['id'] == approver.id
        assert view['approved_at'].endswith('Z')

    def test_an_approved_registration_with_neither_omits_both(self, env, applicant):
        registration = UserRegistration(user_id=applicant.id, answer='because', status=1)
        db.session.add(registration)
        db.session.commit()

        view = self._view(registration)

        assert view['status'] == 'approved'
        assert 'approved_by' not in view
        assert 'approved_at' not in view

    def test_a_throwaway_email_is_flagged_when_the_feature_is_on(self, env, applicant,
                                                                monkeypatch, tmp_path):
        """The flag is off by default, and the list of domains is a file this repository does not ship. The view opens
        a fixed relative path, so the test writes the file there and removes it afterwards.
        """
        monkeypatch.setitem(env.app.config, 'FLAG_THROWAWAY_EMAILS', True)
        listing = 'app/static/tmp/disposable_domains.txt'
        os.makedirs('app/static/tmp', exist_ok=True)
        existed = os.path.isfile(listing)
        if not existed:
            with open(listing, 'w', encoding='utf-8') as handle:
                handle.write('throwaway.example\n')
        try:
            registration = UserRegistration(user_id=applicant.id, answer='because',
                                            status=0)
            db.session.add(registration)
            db.session.commit()

            view = self._view(registration)

            assert view['throwaway_email'] is True
        finally:
            if not existed:
                os.remove(listing)

    def test_an_ordinary_email_is_not_flagged(self, env, applicant, monkeypatch):
        """The applicant's address is the same one. With the flag off, the list is not read."""
        monkeypatch.setitem(env.app.config, 'FLAG_THROWAWAY_EMAILS', False)
        registration = UserRegistration(user_id=applicant.id, answer='because', status=0)
        db.session.add(registration)
        db.session.commit()

        view = self._view(registration)

        assert 'throwaway_email' not in view
