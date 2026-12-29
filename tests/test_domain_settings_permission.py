"""`edit domain settings`: how one domain behaves, for somebody who runs that domain and nothing else.

Its holder may be a customer, so the list of what it changes is held here as well as in the code: a setting added to the
Misc page is out of reach until it is placed in one of the two lists below.
"""
import re

import pytest

from app import db
from app.admin.routes import DOMAIN_JOINING, DOMAIN_SETTINGS, INSTANCE_WIDE, JOINING, MISC_SETTINGS
from app.models import DomainConfig, Site, SiteDomain, default_config
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import grant_permission, grant_permissions, limit_role, make_user
from tests.test_admin_misc_tenant import english, get, options, post, tag  # noqa: F401 (english is a fixture)
from tests.test_admin_site_profile import csrf, login

pytestmark = pytest.mark.usefixtures('site')

CHANGES = {'enable_downvotes', 'enable_gif_reply_rep_decrease', 'enable_chan_image_filter', 'enable_this_comment_filter',
           'allow_local_image_posts', 'community_creation_admin_only', 'show_inoculation_block', 'default_filter',
           'local_feed_all_domains', 'language_id', 'meme_comms_low_quality', 'public_modlog', 'choose_topics',
           'filter_selection', 'enable_nsfw', 'enable_nsfl'}
REFUSED = {'additional_js', 'reports_email_admins', 'application_question', 'auto_decline_referrers',
           'allow_default_user_add_remote_community', 'email_verification', 'captcha_enabled', 'captcha_kind',
           'referral_generators', 'referral_max_per_code', 'referral_max_per_user', 'registration_approved_email',
           'allow_video_file_uploads', 'allow_audio_file_uploads', 'enable_report_em_dash_replies',
           'limit_one_em_report_per_user', 'ban_posts', 'max_album_images', 'nsfw_country_restriction',
           'auto_decline_countries', 'max_video_upload_mb', 'max_audio_upload_mb', 'redirect_policy'}


def client_of(app, user):
    client = app.test_client()
    login(client, user)
    return client, csrf(app, client)


@pytest.fixture
def owner_user(admin_domain_branding_domains):
    """Holds `edit domain settings` on the shop domain alone."""
    user = make_user(admin_domain_branding_domains['instance'], 'shopowner', local=True)
    user.verified = True
    db.session.commit()
    limit_role(grant_permission(user, 'edit domain settings'), admin_domain_branding_domains['shop'])
    return user


@pytest.fixture
def owner(app, owner_user):
    return client_of(app, owner_user)


def stored_of(domain) -> dict:
    """Everything the database holds of `domain`'s settings."""
    db.session.expire_all()
    row = db.session.get(SiteDomain, domain.id)
    config = DomainConfig.query.filter_by(site_domain_id=domain.id).first()
    values = {column.name: getattr(config, column.name) for column in DomainConfig.__table__.columns
              if config is not None and column.name not in ('id', 'site_domain_id')}
    values.update({name: getattr(row, name) for name in DOMAIN_JOINING})   # these read NULL as their own default
    return {name: value for name, value in values.items() if value not in (None, '')}


def test_every_setting_of_the_page_is_placed():
    assert DOMAIN_SETTINGS == CHANGES
    assert {setting.field for setting in MISC_SETTINGS} == CHANGES | REFUSED and not CHANGES & REFUSED


@pytest.mark.parametrize('ui', ['classic', 'modern'])
def test_the_holder_sees_what_they_may_change_and_nothing_else(owner, admin_domain_branding_domains, english, ui):  # noqa: F811
    """The rest would tell a customer of spam defences and of the instance's roles."""
    default_config().default_ui = ui
    default_config().auto_decline_referrers = 'spammers.example'
    db.session.commit()
    clear_domain_cache()
    body = get(owner[0], '/admin/misc')
    assert ('m-admin' in body) is (ui == 'modern')
    assert 'Misc settings: shop.example.org' in body and 'href="/admin/misc"' in body
    for field in CHANGES | {'registration_mode'}:
        assert ' disabled' not in tag(body, field), field
    named = set(re.findall(r'<(?:input|textarea|select)[^>]*\bname="([^"]+)"', body))
    assert not named & (REFUSED | set(INSTANCE_WIDE) | {'private_instance', *DOMAIN_JOINING})
    assert 'spammers.example' not in body and 'role-edit domain settings' not in body
    assert 'Changing this needs' not in body and '2-letter country codes' not in body
    assert '/admin/video_hls' not in body and 'Danger Zone' not in body


def test_a_save_changes_the_listed_fields(owner, admin_domain_branding_domains, english):  # noqa: F811
    shop = admin_domain_branding_domains['shop']
    response = post(owner, shop, enable_downvotes='n', enable_nsfw='y', public_modlog='y', default_filter='local',
                    language_id=str(english.id), registration_mode='Closed')
    assert response.status_code == 200 and 'Settings saved.' in response.get_data(as_text=True)
    stored = stored_of(shop)
    assert (stored['enable_downvotes'], stored['enable_nsfw'], stored['public_modlog'], stored['default_filter'],
            stored['language_id'], stored['registration_mode']) == (False, True, True, 'local', english.id, 'Closed')


def test_a_posted_field_outside_the_list_changes_nothing(owner, admin_domain_branding_domains, english):  # noqa: F811
    """The form shows them disabled; a request can still name them."""
    shop = admin_domain_branding_domains['shop']
    row = db.session.get(SiteDomain, shop.id)
    row.lapse_grace_days = 5
    row.config().max_album_images = 3
    db.session.commit()
    before = stored_of(shop)
    site_before = {column.name: getattr(db.session.get(Site, 1), column.name) for column in Site.__table__.columns}
    response = post(owner, shop, additional_js='alert(1)', reports_email_admins='y', application_question='why?',
                    auto_decline_referrers='x.example', allow_default_user_add_remote_community='y',
                    email_verification='n', captcha_enabled='n', captcha_kind='image', referral_generators='all',
                    referral_max_per_code='9', referral_max_per_user='9', registration_approved_email='hello',
                    allow_video_file_uploads='users', allow_audio_file_uploads='users',
                    enable_report_em_dash_replies='y', limit_one_em_report_per_user='y', ban_posts='y',
                    max_album_images='9', nsfw_country_restriction='GB', auto_decline_countries='GB',
                    max_video_upload_mb='900', max_audio_upload_mb='900', private_instance='y', paid_membership='y',
                    referral_codes='y', lapse_grace_days='99', honeypot='y', read_posts_cutoff='3',
                    redirect_policy='any', log_activitypub_json='y', remote_image_cache_days='1')
    assert response.status_code == 200 and 'Settings saved.' in response.get_data(as_text=True)
    assert stored_of(shop) == before
    site = db.session.get(Site, 1)
    assert {name for name, value in site_before.items() if getattr(site, name) != value} <= {'updated'}


def test_it_reaches_no_other_domain(owner, admin_domain_branding_domains, english):  # noqa: F811
    for name in ('first', 'onion'):
        domain = admin_domain_branding_domains[name]
        assert 'Misc settings: shop.example.org' in get(owner[0], f'/admin/misc?domain={domain.id}')
        response = post(owner, domain, enable_downvotes='n')
        assert response.status_code == 302 and '/auth/permission_denied' in response.headers['Location']
    assert default_config().enable_downvotes is not False
    assert 'enable_downvotes' not in stored_of(admin_domain_branding_domains['onion'])


def test_held_everywhere_it_still_does_not_reach_the_default_domain(app, admin_domain_branding_domains, english):  # noqa: F811
    """Every other domain inherits the default domain's settings, so they stay with `change instance settings`."""
    user = make_user(admin_domain_branding_domains['instance'], 'everywhere', local=True)
    user.verified = True
    db.session.commit()
    grant_permission(user, 'edit domain settings')
    everywhere = client_of(app, user)
    post(everywhere, admin_domain_branding_domains['shop'], enable_downvotes='n')
    assert stored_of(admin_domain_branding_domains['shop'])['enable_downvotes'] is False
    response = post(everywhere, admin_domain_branding_domains['first'], enable_downvotes='n')
    assert response.status_code == 302 and '/auth/permission_denied' in response.headers['Location']


def modes(client) -> list[str]:
    return [value for value, _label, _selected in options(get(client, '/admin/misc'), 'registration_mode')]


def test_registration_is_open_or_closed(owner, admin_domain_branding_domains, english):  # noqa: F811
    """What is set already stays on offer, so that saving another field does not change it."""
    shop = admin_domain_branding_domains['shop']
    untouched = stored_of(shop)
    assert modes(owner[0]) == ['', 'Open', 'Closed']
    post(owner, shop, registration_mode='RequireApplication', enable_downvotes='n')
    assert stored_of(shop) == untouched   # refused whole
    db.session.get(SiteDomain, shop.id).config().registration_mode = 'RequireApplication'
    db.session.commit()
    assert set(modes(owner[0])) == {'Open', 'Closed', 'RequireApplication'}
    post(owner, shop, registration_mode='RequireApplication', enable_downvotes='n')
    assert stored_of(shop) == {**untouched, 'registration_mode': 'RequireApplication', 'enable_downvotes': False}
    post(owner, shop, registration_mode='Open')
    assert stored_of(shop)['registration_mode'] == 'Open'


def test_with_manage_domains_too_every_mode_is_offered(app, owner_user, admin_domain_branding_domains, english):  # noqa: F811
    grant_permissions(owner_user, 'manage domains')
    client, _token = client_of(app, owner_user)
    get(client, f"/admin/misc?domain={admin_domain_branding_domains['shop'].id}")
    assert {'RequireApplication', 'ReferralCode'} <= set(modes(client))


def test_the_domains_page_links_to_the_settings_of_a_domain_they_may_change(app, owner_user, admin_domain_branding_domains):
    shop, onion = admin_domain_branding_domains['shop'], admin_domain_branding_domains['onion']
    limit_role(grant_permission(owner_user, 'edit domain branding'), shop, onion)
    body = get(client_of(app, owner_user)[0], '/admin/domains')
    assert f'/admin/misc?domain={shop.id}' in body and f'/admin/misc?domain={onion.id}' not in body


def test_with_change_instance_settings_too_the_whole_page_shows(app, owner_user, admin_domain_branding_domains, english):  # noqa: F811
    grant_permissions(owner_user, 'change instance settings')
    body = get(client_of(app, owner_user)[0], f"/admin/misc?domain={admin_domain_branding_domains['shop'].id}")
    assert ' disabled' not in tag(body, 'additional_js') and ' disabled' not in tag(body, 'registration_mode')
    assert ' disabled' in tag(body, 'private_instance') and ' disabled' in tag(body, 'paid_membership')


def test_nobody_else_opens_the_page(app, admin_domain_branding_domains):
    user = make_user(admin_domain_branding_domains['instance'], 'ordinary', local=True)
    user.verified = True
    db.session.commit()
    client, _token = client_of(app, user)
    forget_login()
    response = client.get('/admin/misc')
    assert response.status_code == 302 and '/auth/permission_denied' in response.headers['Location']
