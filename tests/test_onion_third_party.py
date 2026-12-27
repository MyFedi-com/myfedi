"""OAuth login and connect, and Stripe checkout, are unavailable on the onion, because their redirect_uri or
success_url would name the onion host to the provider. The buttons are hidden, and the routes refuse without building
a provider URL. Clearnet keeps them.
"""
import sys
from unittest.mock import MagicMock, patch

import pytest

from app import db
from app.models import Site, SiteDomain
from app.tables.payments import MemberSubscription, Offer
from app.storefront import clear_domain_cache
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

PROXY = '10.89.0.2'
ONION_HEADERS = {'X-PieFed-Via': 'onion', 'X-Forwarded-For': '10.89.0.7'}
PROVIDERS = ['google', 'mastodon', 'discord']
OAUTH_CONFIG = {'GOOGLE_OAUTH_CLIENT_ID': 'g', 'MASTODON_OAUTH_CLIENT_ID': 'm', 'DISCORD_OAUTH_CLIENT_ID': 'd'}
STRIPE_CONFIG = {'STRIPE_SECRET_KEY': 'sk_test'}


@pytest.fixture
def configured(app, db_session, monkeypatch):
    """A site with an onion, open registration, every OAuth provider, and Stripe with one plan. Yields a verified
    account.
    """
    if SiteDomain.query.filter_by(domain='test.piefed.local').first() is None:   # the canonical host stays served
        db.session.add(SiteDomain(domain='test.piefed.local', scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain='abc.onion', scheme='http', federates=False))
    db.session.commit()
    clear_domain_cache()
    site = db.session.get(Site, 1)
    site.registration_mode = 'Open'
    site.tos_url = None
    site.application_question = ''
    db.session.commit()
    for key, value in {**OAUTH_CONFIG, **STRIPE_CONFIG, 'ONION_PROXY_IP': PROXY}.items():
        monkeypatch.setitem(app.config, key, value)
    user = make_user(make_instance('test.piefed.local', software='piefed'), 'donor', local=True)
    user.email = 'donor@example.com'
    db.session.add(Offer(provider_kind='stripe', kind='subscription', title='A small amount', offer_group='tiers',
                         provider_price_id='price_small'))
    user.verified = True
    db.session.commit()
    yield user
    clear_domain_cache()


def visit(app, user, path, onion):
    """GET `path` on the onion or on clearnet, signed in as `user` unless it is None."""
    client = app.test_client()
    if user is not None:
        with client.session_transaction(base_url='http://abc.onion' if onion else None) as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
    if not onion:
        return client.get(path)
    # a cookieless onion request is sent out and back to pick up its session cookie
    response = None
    for _ in range(3):
        response = client.get(path, base_url='http://abc.onion', headers=ONION_HEADERS,
                              environ_base={'REMOTE_ADDR': PROXY})
        if response.status_code != 303:
            break
        path = response.headers['Location']
    return response


def rendered_flags(app, path, onion):
    """The OAuth flags a login or registration page is rendered with. render_template is patched because the suite
    runs without CSRF, and the real form template needs its token.
    """
    with patch('app.auth.util.render_template', return_value='rendered') as render:
        visit(app, None, path, onion)
    return {key: bool(render.call_args.kwargs.get(key)) for key in ('google_oauth', 'mastodon_oauth', 'discord_oauth')}


@pytest.mark.parametrize('path', ['/auth/login', '/auth/register'])
def test_the_onion_pages_have_no_oauth_buttons(app, configured, path):
    assert rendered_flags(app, path, onion=True) == {'google_oauth': False, 'mastodon_oauth': False,
                                                     'discord_oauth': False}


@pytest.mark.parametrize('path, flags', [
    ('/auth/login', {'google_oauth': True, 'mastodon_oauth': True, 'discord_oauth': True}),
    ('/auth/register', {'google_oauth': False, 'mastodon_oauth': True, 'discord_oauth': True})])
def test_the_clearnet_pages_keep_their_oauth_buttons(app, configured, path, flags):
    assert rendered_flags(app, path, onion=False) == flags


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('route, signed_in, refused_to', [('login', False, '/auth/login'),
                                                          ('connect', True, '/user/connect_oauth')])
def test_the_onion_refuses_to_start_an_oauth_flow(app, configured, provider, route, signed_in, refused_to):
    with patch('app.auth.routes.oauth') as fake:
        response = visit(app, configured if signed_in else None, f'/auth/{provider}_{route}', onion=True)
    assert response.status_code == 302
    assert response.headers['Location'].endswith(refused_to)
    assert not getattr(fake, provider).authorize_redirect.called


@pytest.mark.parametrize('provider', PROVIDERS)
def test_the_clearnet_still_redirects_to_the_provider(app, configured, provider):
    with patch('app.auth.routes.oauth') as fake:
        getattr(fake, provider).authorize_redirect.return_value = 'redirected'
        response = visit(app, None, f'/auth/{provider}_login', onion=False)
    assert response.data == b'redirected'


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('route, signed_in, refused_to', [('authorize', False, '/auth/login'),
                                                          ('connect_callback', True, '/user/connect_oauth')])
def test_the_onion_refuses_an_oauth_callback(app, configured, provider, route, signed_in, refused_to):
    with patch('app.auth.routes.oauth') as fake, patch('app.auth.routes.handle_oauth_authorize') as handle:
        response = visit(app, configured if signed_in else None, f'/auth/{provider}_{route}', onion=True)
    assert response.status_code == 302
    assert response.headers['Location'].endswith(refused_to)
    assert not handle.called and not getattr(fake, provider).authorize_access_token.called


def test_the_onion_connect_page_offers_no_providers(app, configured):
    with patch('app.user.routes.render_template', return_value='rendered') as render:
        visit(app, configured, '/user/connect_oauth', onion=True)
    assert render.call_args.kwargs['oauth_providers'] == {'google': False, 'mastodon': False, 'discord': False}


def test_the_onion_has_no_plans_page(app, configured):
    assert visit(app, configured, '/donations', onion=True).status_code == 404


def test_the_clearnet_plans_page_offers_the_plans(app, configured):
    assert 'A small amount' in visit(app, configured, '/donations', onion=False).get_data(as_text=True)


def test_the_onion_shows_a_link_and_no_stripe_offer(app, configured):
    db.session.add(Offer(provider_kind='link', kind='link', title='Our Ko-fi', offer_group='links',
                         url='https://ko-fi.example/us'))
    db.session.commit()
    body = visit(app, configured, '/donations', onion=True).get_data(as_text=True)
    assert 'Our Ko-fi' in body and 'A small amount' not in body and '/donations/checkout/' not in body


def test_the_onion_shows_no_subscriptions_or_card_button_with_a_link_on_offer(app, configured):
    configured.stripe_customer_id = 'cus_test'
    db.session.add(MemberSubscription(user_id=configured.id, provider_kind='stripe', provider_reference='sub_1',
                                      status='active'))
    db.session.add(Offer(provider_kind='link', kind='link', title='Our Ko-fi', offer_group='links',
                         url='https://ko-fi.example/us'))
    db.session.commit()
    body = visit(app, configured, '/donations', onion=True).get_data(as_text=True)
    assert 'Our Ko-fi' in body and 'Cancel regular donation' not in body and 'Update credit card' not in body


def onion_post(app, user, path):
    """POST to `path` on the onion, signed in as `user`."""
    client = app.test_client()
    with client.session_transaction(base_url='http://abc.onion') as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client.post(path, base_url='http://abc.onion', headers=ONION_HEADERS, environ_base={'REMOTE_ADDR': PROXY})


def test_the_onion_shows_no_plans_page_even_to_a_subscriber(app, configured):
    db.session.add(MemberSubscription(user_id=configured.id, provider_kind='stripe', provider_reference='sub_1',
                                      status='active'))
    db.session.commit()
    assert visit(app, configured, '/donations', onion=True).status_code == 404


@pytest.mark.parametrize('path', ['/donations/checkout/{offer}', '/donations/subscriptions/{sub}/cancel',
                                  '/donations/billing'], ids=['checkout', 'cancel', 'billing'])
def test_the_onion_refuses_every_payment_action(app, configured, path):
    configured.stripe_customer_id = 'cus_test'   # or the billing portal would refuse anyway
    subscription = MemberSubscription(user_id=configured.id, provider_kind='stripe', provider_reference='sub_1',
                                      status='active')
    db.session.add(subscription)
    db.session.commit()
    stripe = MagicMock()
    target = path.format(offer=Offer.query.first().id, sub=subscription.id)
    with patch.dict(sys.modules, {'stripe': stripe}):
        response = onion_post(app, configured, target)
    assert response.status_code in (302, 303, 404)   # checkout: 404, as Stripe is no offer there
    assert not stripe.checkout.Session.create.called
    assert not stripe.Subscription.cancel.called and not stripe.billing_portal.Session.create.called
    assert subscription.status == 'active'


def test_the_onion_settings_nav_has_no_connect_oauth_link(app, configured):
    assert '/user/connect_oauth' not in visit(app, configured, '/user/passkeys', onion=True).get_data(as_text=True)


def test_the_clearnet_settings_nav_keeps_the_connect_oauth_link(app, configured):
    assert '/user/connect_oauth' in visit(app, configured, '/user/passkeys', onion=False).get_data(as_text=True)
