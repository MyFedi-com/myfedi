"""The default domain is the admin's to choose.

The default domain's configuration is the row with no domain, and another domain's blank setting takes its value, except
the few each domain holds for itself (OWN_COLUMNS). It is the primary domain, the one the site federates as, until the
admin makes another domain the default on the Domains page: the new default's values become the row with no domain, the
old default keeps its values as its own row, and every other domain's blank settings are then the new default's.
"""
import re

import pytest
from flask import current_app

from app import db
from app.domain_config import default_change, effective, make_default, own_config, own_row
from app.models import DomainConfig, ModLog, Site, SiteDomain, chosen_default_id, default_config
from app.storefront import clear_domain_cache, default_domain, domain_by_id, domain_for_host, domain_rows, \
    primary_domain
from app.utils import get_setting
from tests.factories import INSTANCE_SETTINGS, configure, grant_permission, grant_permissions, make_instance, \
    make_user
from tests.test_admin_site_profile import csrf, login
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')

SHOP = 'shop.example'       # a federating sister
MARKET = 'market.example'   # a local-only clearnet sister
ONION = 'abc.onion'


@pytest.fixture
def world(app, db_session):
    """The primary domain at SERVER_NAME, named and with a logo; the shop, which sets its own name, description and
    sidebar; the market, which sets nothing; and the onion."""
    primary = current_app.config['SERVER_NAME']
    instance = make_instance(primary, software='piefed')
    make_user(instance, 'founder', local=True)   # user 1, who passes every permission check
    db.session.add(SiteDomain(domain=primary, scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain=SHOP, scheme='https', federates=True))
    db.session.add(SiteDomain(domain=MARKET, scheme='https', federates=False))
    db.session.add(SiteDomain(domain=ONION, scheme='http', federates=False))
    db.session.flush()
    site = db.session.get(Site, 1)
    site.name, site.description, site.sidebar, site.logo, site.logo_32 = \
        'Primary', 'The primary site', 'Primary sidebar', '/p.png', '/p32.png'
    site.taglines = ''           # blank on the default: no taglines
    site.enable_nsfw = False
    site.private_instance = False
    default_config().paid_membership = False
    default_config().lapse_grace_days = 9
    shop = db.session.query(SiteDomain).filter_by(domain=SHOP).one()
    configure(shop, name='Shop', description='', sidebar='Shop sidebar', taglines='Buy\nSell', enable_nsfw=True,
              referral_codes=False, lapse_grace_days=3)
    db.session.commit()
    clear_domain_cache()
    yield {name: db.session.query(SiteDomain).filter_by(domain=host).one()
           for name, host in (('primary', primary), ('shop', SHOP), ('market', MARKET), ('onion', ONION))}
    clear_domain_cache()


def fresh(row: SiteDomain) -> SiteDomain:
    db.session.expire_all()
    return db.session.get(SiteDomain, row.id)


def switch(row: SiteDomain):
    change = make_default(row)
    db.session.commit()
    return change


def test_the_primary_domain_is_the_default_until_another_is_chosen(world):
    assert chosen_default_id() is None
    assert world['primary'].is_default and not world['shop'].is_default
    assert default_domain() == primary_domain() and default_domain().is_default
    assert [row.domain for row in domain_rows() if row.is_default] == [world['primary'].domain]


def test_with_no_domain_rows_the_synthesised_primary_is_the_default(app, db_session):
    rows = domain_rows()
    assert len(rows) == 1 and rows[0].is_primary and rows[0].is_default
    assert default_domain() == rows[0]


def test_without_a_site_row_nothing_is_chosen(app, db_session):
    db.session.query(Site).delete()
    db.session.commit()
    assert chosen_default_id() is None


def test_the_new_default_keeps_what_it_showed_and_its_values_become_the_row_with_no_domain(world):
    shop_before = effective(domain_by_id(world['shop'].id))
    switch(world['shop'])
    shop = fresh(world['shop'])
    assert shop.is_default and shop.own_config is None
    assert db.session.query(DomainConfig).filter_by(site_domain_id=shop.id).first() is None
    assert chosen_default_id() == shop.id
    assert default_domain().id == shop.id and primary_domain().id == world['primary'].id
    assert effective(domain_by_id(shop.id)) == shop_before
    row = default_config()
    assert (row.name, row.sidebar, row.taglines, row.enable_nsfw, row.logo) == \
        ('Shop', 'Shop sidebar', 'Buy\nSell', True, '/p.png')   # the logo it inherited is the default's now


def test_the_old_default_keeps_its_values_as_its_own(world):
    before = effective(domain_by_id(world['primary'].id))
    change = switch(world['shop'])
    primary = fresh(world['primary'])
    assert not primary.is_default and primary.own_config is not None
    after = effective(domain_by_id(primary.id))
    assert {name for name in before if before[name] != after[name]} == set(change.blanks)
    assert (primary.own_config.name, primary.own_config.sidebar, primary.own_config.logo) == \
        ('Primary', 'Primary sidebar', '/p.png')
    assert own_row(domain_by_id(primary.id)) is primary.own_config


def test_a_text_the_old_default_left_blank_shows_the_new_defaults(world):
    """Another domain's '' stands for the default's value, so a blank the old default had cannot stay blank."""
    change = default_change(world['shop'])
    assert 'taglines' in change.blanks and 'description' not in change.blanks
    switch(world['shop'])
    assert effective(domain_by_id(world['primary'].id))['taglines'] == 'Buy\nSell'


def test_a_domain_that_set_nothing_now_shows_the_new_default(world):
    change = default_change(world['shop'])
    assert {'name', 'sidebar', 'taglines', 'enable_nsfw'} <= set(dict(change.changes)[MARKET])
    assert 'logo' not in dict(change.changes)[MARKET]   # the shop inherits the primary's logo: no change
    switch(world['shop'])
    market = effective(domain_by_id(world['market'].id))
    assert (market['name'], market['sidebar'], market['enable_nsfw']) == ('Shop', 'Shop sidebar', True)


def test_what_a_domain_set_itself_is_unchanged(world):
    configure(world['market'], name='Market', enable_nsfw=False)
    db.session.commit()
    change = default_change(world['shop'])
    assert 'name' not in dict(change.changes)[MARKET] and 'enable_nsfw' not in dict(change.changes)[MARKET]
    switch(world['shop'])
    market = effective(domain_by_id(world['market'].id))
    assert (market['name'], market['enable_nsfw'], market['sidebar']) == ('Market', False, 'Shop sidebar')


def test_a_domain_whose_values_do_not_change_is_not_listed(world):
    configure(world['market'], **{name: value for name, value in effective(domain_by_id(world['shop'].id)).items()
                                  if value not in (None, '')})
    db.session.commit()
    assert MARKET not in dict(default_change(world['shop']).changes)


def test_each_domains_own_columns_go_with_it(world):
    """What each domain holds for itself (OWN_COLUMNS) is never another's: the old default's move into its own row, the
    new default's into the row with no domain."""
    switch(world['shop'])
    primary, shop = fresh(world['primary']), fresh(world['shop'])
    assert (primary.lapse_grace_days, primary.referral_codes) == (9, True)
    assert (shop.lapse_grace_days, shop.referral_codes, shop.paid_membership) == (3, False, False)
    assert default_config().lapse_grace_days == 3
    assert domain_by_id(world['primary'].id).lapse_grace_days == 9 and domain_by_id(world['shop'].id).lapse_grace_days == 3


def test_an_unset_own_column_of_the_new_default_is_its_default(world):
    switch(world['market'])
    assert (default_config().paid_membership, default_config().referral_codes, default_config().lapse_grace_days) == \
        (False, True, 7)


def test_a_logo_of_the_old_defaults_own_keeps_its_sized_copies(world):
    configure(world['shop'], logo='/s.png')
    db.session.commit()
    switch(world['shop'])
    primary = effective(domain_by_id(world['primary'].id))
    assert (primary['logo'], primary['logo_32']) == ('/p.png', '/p32.png')
    assert effective(domain_by_id(world['shop'].id))['logo_32'] == ''   # the shop's own logo, none of the primary's icons


def test_a_stale_own_row_of_the_old_default_is_overwritten(world):
    db.session.add(DomainConfig(site_domain_id=world['primary'].id, name='Stale'))
    db.session.commit()
    switch(world['shop'])
    rows = db.session.query(DomainConfig).filter_by(site_domain_id=world['primary'].id).all()
    assert len(rows) == 1 and rows[0].name == 'Primary'


def test_making_the_primary_the_default_again_names_none(world):
    switch(world['shop'])
    switch(fresh(world['primary']))
    assert chosen_default_id() is None and fresh(world['primary']).is_default
    assert fresh(world['primary']).own_config is None
    assert effective(domain_by_id(world['primary'].id))['name'] == 'Primary'
    assert effective(domain_by_id(world['shop'].id))['name'] == 'Shop'


def test_a_new_domain_inherits_the_new_default(world):
    switch(world['shop'])
    db.session.add(SiteDomain(domain='new.example', scheme='https', federates=False))
    db.session.commit()
    clear_domain_cache()
    added = domain_for_host('new.example')
    assert not added.is_default and effective(added)['name'] == 'Shop'
    assert effective(added)['private_instance'] is False   # the new default's: readable without login


def test_get_setting_outside_a_request_is_the_primary_domains(app, world):
    default_config().announcement = 'Primary news'
    configure(world['shop'], announcement='Shop news')
    db.session.commit()
    switch(world['shop'])
    assert get_setting('announcement') == 'Primary news'   # outside a request: the primary's, now its own
    with request_on(app, domain_by_id(world['shop'].id)):
        assert get_setting('announcement') == 'Shop news'


def test_the_default_cannot_be_made_the_default(world):
    change = default_change(world['primary'])
    assert change.refusal == f'{world["primary"].domain} is already the default domain.'
    with pytest.raises(ValueError, match='already the default'):
        make_default(world['primary'])


def test_an_onion_cannot_be_the_default(world):
    assert 'onion domain cannot be the default' in default_change(world['onion']).refusal


def test_a_federating_domain_never_comes_to_require_login(world):
    """The market requires login; the shop federates and leaves who may read to the default."""
    configure(world['market'], private_instance=True)
    configure(world['shop'], private_instance=None)
    db.session.commit()
    refusal = default_change(world['market']).refusal
    assert SHOP in refusal and 'cannot come to require login' in refusal
    configure(world['shop'], private_instance=False)
    db.session.commit()
    assert default_change(world['market']).refusal is None


def test_with_no_site_row_nothing_can_be_the_default(world):
    db.session.query(Site).delete()
    db.session.commit()
    assert 'no primary domain row' in default_change(world['shop']).refusal


def test_with_no_primary_row_nothing_can_be_the_default(world):
    world['primary'].is_primary = False
    db.session.commit()
    assert 'no primary domain row' in default_change(world['shop']).refusal


@pytest.fixture
def admin(app, world):
    user = make_user(None, 'domainadmin', local=True)
    user.verified = True
    db.session.commit()
    grant_permissions(user, *INSTANCE_SETTINGS)
    client = app.test_client()
    login(client, user)
    return client, csrf(app, client)


def body_of(client, path) -> str:
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code, response.headers.get('Location'))
    return response.get_data(as_text=True)


def flashes(client) -> list:
    with client.session_transaction() as session:
        return session.pop('_flashes', [])


def test_the_domains_page_marks_the_default_and_the_primary(admin, world):
    body = body_of(admin[0], '/admin/domains')
    assert body.count('>Default</span>') == 1 and body.count('>Primary</span>') == 1
    for name in ('shop', 'market'):
        assert f'/admin/domains/{world[name].id}/default' in body
    assert f'/admin/domains/{world["onion"].id}/default' not in body   # an onion cannot be the default
    assert f'/admin/domains/{world["primary"].id}/default' not in body
    assert f'/admin/site?domain={world["primary"].id}"' not in body    # the default's pages are the site's own
    assert f'/admin/site?domain={world["shop"].id}"' in body


def test_after_a_switch_the_primary_has_pages_of_its_own_and_the_default_has_none(admin, world):
    switch(world['shop'])
    body = body_of(admin[0], '/admin/domains')
    assert f'/admin/site?domain={world["primary"].id}"' in body and f'/admin/misc?domain={world["primary"].id}"' in body
    assert f'/admin/site?domain={world["shop"].id}"' not in body
    assert f'/admin/domains/{world["primary"].id}/delete' not in body   # the primary is never deleted
    assert f'/admin/domains/{world["shop"].id}/delete' not in body      # nor the default
    assert f'/admin/domains/{world["primary"].id}/default' in body


def test_the_page_says_what_a_switch_changes(admin, world):
    body = body_of(admin[0], f'/admin/domains/{world["shop"].id}/default')
    assert f'Make {SHOP} the default domain' in body
    blanks = re.search(r'<ul id="blanks">(.*?)</ul>', body, re.S).group(1)
    assert 'Header taglines' in blanks or 'Taglines' in blanks
    assert MARKET in body and 'Sidebar' in body
    assert f'stays {world["primary"].domain}' in body
    assert 'Make it the default domain' in body


def test_a_page_with_no_other_domain_changing_says_so(admin, world):
    for name in ('market', 'onion'):
        configure(world[name], **{key: value for key, value in effective(domain_by_id(world['shop'].id)).items()
                                  if value not in (None, '')})
    db.session.commit()
    assert 'No other domain shows anything different.' in body_of(admin[0], f'/admin/domains/{world["shop"].id}/default')


def test_a_refused_switch_shows_why_and_offers_no_button(admin, world):
    body = body_of(admin[0], f'/admin/domains/{world["onion"].id}/default')
    assert 'onion domain cannot be the default' in body and 'Make it the default domain' not in body


def test_the_button_makes_it_the_default_and_logs_what_changed(admin, world):
    client, token = admin
    response = client.post(f'/admin/domains/{world["shop"].id}/default', data={'csrf_token': token})
    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/domains')
    assert chosen_default_id() == world['shop'].id
    assert (f'{SHOP} is the default domain now.') in [message for _kind, message in flashes(client)]
    entry = db.session.query(ModLog).filter_by(action='edit_settings').order_by(ModLog.id.desc()).first()
    assert entry is not None and 'name: Primary → Shop' in entry.reason


def test_a_refused_post_changes_nothing(admin, world):
    client, token = admin
    response = client.post(f'/admin/domains/{world["onion"].id}/default', data={'csrf_token': token})
    assert response.status_code == 302 and chosen_default_id() is None
    assert any('onion domain cannot be the default' in message for _kind, message in flashes(client))


def test_an_unknown_domain_is_404(admin, world):
    assert admin[0].get('/admin/domains/999999/default').status_code == 404


@pytest.mark.parametrize('permission', ['manage domains', 'change instance settings'])
def test_it_takes_both_permissions(app, world, permission):
    user = make_user(None, 'halfadmin', local=True)
    user.verified = True
    db.session.commit()
    grant_permission(user, permission)
    client = app.test_client()
    login(client, user)
    token = csrf(app, client)
    response = client.post(f'/admin/domains/{world["shop"].id}/default', data={'csrf_token': token})
    assert response.status_code == 302 and 'default' not in response.headers['Location']
    assert chosen_default_id() is None
    if permission == 'manage domains':
        assert '/default"' not in body_of(client, '/admin/domains')   # no link to what it may not do


def test_the_default_cannot_be_deleted(admin, world):
    switch(world['shop'])
    client, token = admin
    client.post(f'/admin/domains/{world["shop"].id}/delete', data={'csrf_token': token})
    assert db.session.get(SiteDomain, world['shop'].id) is not None
    assert any('default domain cannot be deleted' in message for _kind, message in flashes(client))


def test_the_settings_pages_edit_the_new_default_with_no_domain_picked(admin, world):
    switch(world['shop'])
    body = body_of(admin[0], '/admin/site')
    assert 'value="Shop"' in body
    assert f'{SHOP} (default domain)' in body_of(admin[0], f'/admin/site?domain={world["primary"].id}')


def test_the_primary_is_a_sister_on_its_settings_page_once_another_is_the_default(admin, world):
    switch(world['shop'])
    body = body_of(admin[0], f'/admin/site?domain={world["primary"].id}')
    assert f'Site profile: {world["primary"].domain}' in body
    assert "The default domain&#39;s" in body or "The default domain's" in body


def test_a_branding_holder_on_the_primary_may_edit_it_once_it_is_not_the_default(app, world):
    from flask_login import login_user

    from app.admin.tenant import may_edit_branding
    from tests.factories import limit_role
    user = make_user(None, 'primarybrander', local=True)
    db.session.commit()
    limit_role(grant_permission(user, 'edit domain branding'), domain_by_id(world['primary'].id))
    with app.test_request_context():
        login_user(user)
        assert not may_edit_branding(domain_by_id(world['primary'].id))
        switch(world['shop'])
        assert may_edit_branding(domain_by_id(world['primary'].id))
        assert not may_edit_branding(domain_by_id(world['shop'].id))
