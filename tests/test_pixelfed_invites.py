"""Pixelfed's sign-up modes mapped onto PieFed's (spec 2026-11-30-peertube-pixelfed-completion §14.8): the pre-flight
(`iarpfc`) says whether the web form takes anyone without a code, and admin invites are PieFed's referral codes in
referral-code mode (`invite/admin/verify`, `uc`, `ec`). The older link sign-up (iar, iarc, iarer) stays refused."""
from datetime import timedelta

import pytest

from app import db
from app.models import User, utcnow
from app.tables.payments import MemberSubscription, Offer
from app.organizer_reward import OFFERS_SETTING
from app.shared import sign_up_blocks
from app.referral import REFERRAL_MODE, generate_code
from app.utils import set_setting
from tests.factories import make_community, make_user


@pytest.fixture
def world(app, api_baseline):
    site = api_baseline.site
    site.registration_mode, site.private_instance = REFERRAL_MODE, False
    db.session.commit()
    set_setting('referral_generators', 'all')
    referrer = make_user(None, 'inviter', local=True)
    generate_code(referrer)
    db.session.commit()
    return {'client': app.test_client(), 'site': site, 'code': referrer.referral_code, 'referrer': referrer}


def _post(world, kind, **fields):
    return world['client'].post(f'/api/v1.1/auth/invite/admin/{kind}', json=fields)


@pytest.mark.parametrize('mode, is_open', [('Open', True), ('RequireApplication', True), (REFERRAL_MODE, False),
                                           ('Closed', False)])
def test_the_preflight_says_whether_anyone_may_sign_up_and_that_the_link_sign_up_is_off(world, mode, is_open):
    world['site'].registration_mode = mode
    db.session.commit()
    assert world['client'].get('/api/v1.1/auth/iarpfc').get_json() == {'open': is_open, 'iara': False}


def test_a_referral_code_is_an_invite(world):
    assert _post(world, 'verify', token=world['code']).get_json() == {'message': None, 'max_uses': None, 'sev': False}
    set_setting('referral_max_per_code', 5)
    assert _post(world, 'verify', token=world['code']).get_json()['max_uses'] == 5


def test_an_invites_max_uses_never_reveals_an_organizers_quota(world):
    """Anyone holding a code may ask, so an organizer's code reports the site's cap, not the organizer quota that
    would tell which tier they pay for (spec 2026-12-17 D3; security review 2026-12-17)."""
    set_setting('referral_max_per_code', 5)
    offer = Offer(provider_kind='btcpay', kind='subscription', title='Organizer', offer_group='tiers',
                  amount_minor=1500, currency='usd', interval='month')
    db.session.add(offer)
    db.session.commit()
    set_setting(OFFERS_SETTING, [offer.id])
    referrer = User.query.filter_by(referral_code=world['code']).one()
    db.session.add(MemberSubscription(user_id=referrer.id, offer_id=offer.id, provider_kind='btcpay',
                                      provider_reference='organizer-invite', status='active',
                                      current_period_end=utcnow() + timedelta(days=30)))
    db.session.commit()
    assert _post(world, 'verify', token=world['code']).get_json()['max_uses'] == 5


@pytest.mark.parametrize('token', ['not-a-code', '', None, 5, '00000000-0000-0000-0000-000000000000'])
def test_anything_else_is_no_invite(world, token):
    for kind in ('verify', 'uc', 'ec'):
        response = _post(world, kind, token=token, username='fine', email='a@example.com')
        assert response.status_code == 404 and response.get_json() == {'error': 'Invites are not offered here'}


def test_invites_are_off_outside_referral_mode(world):
    world['site'].registration_mode = 'Open'
    db.session.commit()
    assert _post(world, 'verify', token=world['code']).status_code == 404


def test_a_used_up_code_is_no_invite(world, monkeypatch):
    monkeypatch.setattr('app.referral.under_caps', lambda user: False)
    assert _post(world, 'verify', token=world['code']).status_code == 404


def test_a_signed_in_app_is_not_signing_up(world):
    response = world['client'].post('/api/v1.1/auth/invite/admin/verify', json={'token': world['code']},
                                    headers={'Authorization': 'Bearer anything'})
    assert response.status_code == 404


def test_a_name_is_checked_by_the_web_forms_rules(world):
    make_community('takenname')
    make_user(None, 'takenperson', local=True)
    db.session.commit()
    assert _post(world, 'uc', token=world['code'], username='freename').get_json() == []
    for name in ('takenperson', 'takenname', 'has space', 'bad@name', '', 'wh!at'):
        response = _post(world, 'uc', token=world['code'], username=name)
        assert response.status_code == 400 and response.get_json()['username'], name


def test_an_address_is_checked_without_saying_whether_it_has_an_account(world, api_baseline):
    owner = make_user(None, 'hasaddress', local=True)
    owner.email = 'taken@example.com'
    db.session.commit()
    sign_up_blocks.add_email_domain_block(api_baseline.user1, 'blocked.example')
    assert _post(world, 'ec', token=world['code'], email='taken@example.com').get_json() == []
    assert _post(world, 'ec', token=world['code'], email='new@example.com').get_json() == []
    for address in ('not an address', '', 'x@blocked.example'):
        response = _post(world, 'ec', token=world['code'], email=address)
        assert response.status_code == 400 and response.get_json()['email'], address


@pytest.mark.parametrize('method, path', [('post', '/api/v1.1/auth/iar'), ('post', '/api/v1.1/auth/iarc'),
                                          ('get', '/api/v1.1/auth/iarer')])
def test_the_older_link_sign_up_stays_refused(world, method, path):
    assert getattr(world['client'], method)(path, json={}).status_code == 404


def test_invites_are_not_offered_on_the_onion(world, monkeypatch):
    monkeypatch.setattr('app.mastodon.pixelfed_signup.is_onion_request', lambda: True)
    assert _post(world, 'verify', token=world['code']).status_code == 404


def test_a_private_instance_answers_them_as_its_register_page_is_open(world):
    world['site'].private_instance = True
    db.session.commit()
    assert world['client'].get('/api/v1.1/auth/iarpfc').status_code == 200
    assert _post(world, 'verify', token=world['code']).status_code == 200
