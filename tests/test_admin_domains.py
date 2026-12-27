"""The admin "Domains" page: listing, adding and deleting the site's domains, and what it refuses."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import current_app

from app import db
from app.domain_config import effective
from app.models import Instance, InstanceBlock, Site, SiteDomain, refuse_a_federating_onion
from app.storefront import clear_domain_cache, domain_for_host
from tests.factories import grant_permissions, INSTANCE_SETTINGS, grant_permission, make_instance, make_user
from tests.test_admin_site_profile import csrf, login

pytestmark = pytest.mark.usefixtures('site')


def _admin(name='domainadmin'):
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)  # user 1 passes every check
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    grant_permissions(user, *INSTANCE_SETTINGS)
    return user


def _default_row():
    row = SiteDomain(domain=current_app.config['SERVER_NAME'], scheme='https', federates=True,
                     is_primary=True)
    db.session.add(row)
    db.session.commit()
    return row


def _form(token, **overrides):
    """The add-domain form's data: a local-only onion unless `overrides` says otherwise."""
    data = {'domain': 'abc.onion', 'scheme': 'https', 'federates': '', 'registration_mode': 'Closed',
            'csrf_token': token, 'submit': 'Add'}
    data.update(overrides)
    return data


def _domains():
    return {r.domain for r in db.session.query(SiteDomain).all()}


def test_non_admin_forbidden(app):
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)
    staff = make_user(instance, 'staffer', local=True)
    staff.verified = True
    db.session.commit()
    grant_permission(staff, 'approve registrations')
    client = app.test_client()
    login(client, staff)
    response = client.get('/admin/domains')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']


def test_add_domain(app):
    client = app.test_client()
    login(client, _admin())
    response = client.post('/admin/domains', data=_form(csrf(app, client), domain='ABC.onion'))
    assert response.status_code == 302
    row = db.session.query(SiteDomain).filter_by(domain='abc.onion').one()
    assert (row.is_onion, row.is_primary, row.scheme, row.federates, row.registration_mode) == \
           (True, False, 'http', False, 'Closed')
    assert effective(row)['private_instance'] is False
    assert domain_for_host('abc.onion') is not None


def test_the_form_offers_no_scheme_choice(app):
    """https is the only scheme the form sends, as a hidden field: the web is https-only."""
    client = app.test_client()
    login(client, _admin())
    page = client.get('/admin/domains').get_data(as_text=True)
    assert not re.search(r'<select[^>]*name="scheme"', page)
    tags = re.findall(r'<input[^>]*name="scheme"[^>]*>', page)
    assert len(tags) == 1 and 'type="hidden"' in tags[0] and 'value="https"' in tags[0]


def test_a_clearnet_domain_is_https(app):
    client = app.test_client()
    login(client, _admin())
    client.post('/admin/domains', data=_form(csrf(app, client), domain='shop.example'))
    assert db.session.query(SiteDomain).filter_by(domain='shop.example').one().scheme == 'https'


def test_a_posted_http_scheme_is_refused(app):
    """The hidden field cannot be edited back to http."""
    client = app.test_client()
    login(client, _admin())
    response = client.post('/admin/domains', data=_form(csrf(app, client), domain='shop.example', scheme='http'))
    assert response.status_code == 200
    assert 'shop.example' not in _domains()


def test_the_form_adds_a_second_federating_domain_with_its_keys_and_instance_row(app):
    """The new row gets its own key pair and its own instance row, never the primary's."""
    default = _default_row()
    client = app.test_client()
    login(client, _admin())
    response = client.post('/admin/domains', data=_form(csrf(app, client), domain='shop.example',
                                                        scheme='https', federates='y', registration_mode=''))
    assert response.status_code == 302
    row = db.session.query(SiteDomain).filter_by(domain='shop.example').one()
    assert (row.federates, row.is_primary) == (True, False)
    assert row.public_key.startswith('-----BEGIN PUBLIC KEY-----')
    assert row.private_key.startswith('-----BEGIN PRIVATE KEY-----')
    assert row.public_key != default.public_key
    assert db.session.get(Instance, row.instance_id).domain == 'shop.example'
    assert row.instance_id != default.instance_id


def test_the_federation_lock_still_refuses_flipping_a_form_made_domain_with_owners(app):
    _default_row()
    client = app.test_client()
    login(client, _admin())
    client.post('/admin/domains', data=_form(csrf(app, client), domain='shop.example', federates='y'))
    row = db.session.query(SiteDomain).filter_by(domain='shop.example').one()
    make_user(db.session.get(Instance, row.instance_id), 'shopper', local=True).site_domain_id = row.id
    db.session.commit()
    with pytest.raises(ValueError):
        row.federates = False


def test_the_federates_box_starts_unticked(app):
    client = app.test_client()
    login(client, _admin())
    page = client.get('/admin/domains').get_data(as_text=True)
    box = page[page.index('id="federates"') - 200:page.index('id="federates"') + 200]
    assert 'checked' not in box


def test_add_seeds_default_when_table_empty(app):
    client = app.test_client()
    login(client, _admin())
    client.post('/admin/domains', data=_form(csrf(app, client)))
    default = db.session.query(SiteDomain).filter_by(is_primary=True).one()
    assert default.domain == current_app.config['SERVER_NAME']


def test_add_leaves_existing_default(app):
    _default_row()
    client = app.test_client()
    login(client, _admin())
    client.post('/admin/domains', data=_form(csrf(app, client), federates=''))
    assert db.session.query(SiteDomain).filter_by(is_primary=True).count() == 1
    assert db.session.query(SiteDomain).filter_by(domain='abc.onion').one().federates is False


@pytest.mark.parametrize('bad', ['https://x.y', 'x y', '', 'x.y:80', 'a..b', 'x_y.z', 'é.com'])
def test_invalid_domain_rejected(app, bad):
    client = app.test_client()
    login(client, _admin())
    response = client.post('/admin/domains', data=_form(csrf(app, client), domain=bad))
    assert response.status_code == 200
    assert db.session.query(SiteDomain).count() == 0


def test_duplicate_rejected(app):
    _default_row()
    client = app.test_client()
    login(client, _admin())
    token = csrf(app, client)
    client.post('/admin/domains', data=_form(token))
    response = client.post('/admin/domains', data=_form(token, domain='Abc.Onion.'))
    assert response.status_code == 200
    assert b'already' in response.data
    assert db.session.query(SiteDomain).filter_by(domain='abc.onion').count() == 1


def test_the_primary_domain_is_locked(app):
    _default_row()
    other = SiteDomain(domain='abc.onion', scheme='http')
    db.session.add(other)
    db.session.commit()
    client = app.test_client()
    login(client, _admin())
    token = csrf(app, client)
    html = client.get('/admin/domains').get_data(as_text=True)
    assert 'type="radio"' not in html and html.count('>Primary</span>') == 1
    assert 'Changing the primary domain is not supported yet.' in html
    client.post('/admin/domains', data=_form(token, domain='def.onion', is_primary='y',
                                             default=str(other.id)))
    db.session.expire_all()
    assert db.session.query(SiteDomain).filter_by(is_primary=True).one().domain == \
           current_app.config['SERVER_NAME']
    assert db.session.query(SiteDomain).filter_by(domain='def.onion').one().is_primary is False


def test_cannot_delete_default(app):
    default = _default_row()
    client = app.test_client()
    login(client, _admin())
    client.post(f'/admin/domains/{default.id}/delete', data={'csrf_token': csrf(app, client)})
    assert default.domain in _domains()


def test_delete_non_default_and_missing(app):
    _default_row()
    other = SiteDomain(domain='abc.onion', scheme='http')
    db.session.add(other)
    db.session.commit()
    client = app.test_client()
    login(client, _admin())
    token = csrf(app, client)
    assert client.post(f'/admin/domains/{other.id}/delete', data={'csrf_token': token}).status_code == 302
    assert 'abc.onion' not in _domains()
    assert domain_for_host('abc.onion') is None
    assert client.post('/admin/domains/99999/delete', data={'csrf_token': token}).status_code == 404


def test_empty_table_shows_implicit_primary(app):
    client = app.test_client()
    login(client, _admin())
    html = client.get('/admin/domains').get_data(as_text=True)
    assert current_app.config['SERVER_NAME'] in html


def test_page_says_later_release_and_dns(app):
    _default_row()
    client = app.test_client()
    login(client, _admin())
    html = client.get('/admin/domains').get_data(as_text=True)
    assert html.count('A paid domain is set up on its Misc page') >= 1
    assert 'configured on the server' in html
    assert 'DNS' in html and 'TLS' in html and 'Tor' in html


def _onion_row():
    _default_row()
    row = SiteDomain(domain='abc.onion', scheme='http', federates=False)
    db.session.add(row)
    db.session.commit()
    clear_domain_cache()
    return row


def _delete(app, row):
    client = app.test_client()
    login(client, _admin())
    client.post(f'/admin/domains/{row.id}/delete', data={'csrf_token': csrf(app, client)})
    return client


def test_deleting_a_domain_deletes_its_instance_row_so_no_peer_list_names_it(app):
    row = _onion_row()
    instance_id = row.instance_id
    peer = make_instance('peer.example', software='piefed')
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    client = _delete(app, row)
    assert 'abc.onion' not in _domains()
    assert db.session.get(Instance, instance_id) is None
    assert Instance.query.filter(db.func.lower(Instance.domain) == 'abc.onion').first() is None
    for path in ('/instances', '/api/v3/federated_instances'):
        body = client.get(path).get_data(as_text=True)
        assert peer.domain in body and 'abc.onion' not in body, path


@pytest.mark.parametrize('reference', ['user', 'block'])
def test_a_domain_whose_instance_row_is_referenced_is_not_deleted(app, reference):
    row = _onion_row()
    instance_id = row.instance_id
    make_instance('peer.example', software='piefed')
    if reference == 'user':
        make_user(db.session.get(Instance, instance_id), 'stray')
    else:
        blocker = make_user(make_instance('test.piefed.local', software='piefed'), 'blocker', local=True)
        db.session.add(InstanceBlock(user_id=blocker.id, instance_id=instance_id))
    db.session.commit()
    client = _delete(app, row)
    assert 'abc.onion' in _domains()
    assert db.session.get(Instance, instance_id) is not None
    html = client.get('/admin/domains').get_data(as_text=True)
    assert 'This domain still has content, blocks or other records on its instance row' in html


def test_a_federating_onion_domain_is_refused_by_the_form(app):
    """An onion host is never published to the fediverse."""
    client = app.test_client()
    login(client, _admin())
    response = client.post('/admin/domains', data=_form(csrf(app, client), domain='def.onion', federates='y'))
    assert response.status_code == 200
    assert 'def.onion' not in _domains()
    assert 'An onion domain never federates' in response.get_data(as_text=True)


def test_a_federating_onion_domain_is_refused_by_the_model(app):
    for row in (SiteDomain(domain='def.onion', scheme='http', federates=True),
                SiteDomain(federates=True, scheme='http', domain='late.onion')):   # whichever is set first
        db.session.add(row)
        with pytest.raises(ValueError):
            db.session.flush()
        db.session.rollback()
    quiet = SiteDomain(domain='quiet.onion', scheme='http')
    db.session.add(quiet)
    db.session.commit()
    assert quiet.federates is False
    with pytest.raises(ValueError):
        quiet.federates = True
    db.session.rollback()
    onion_install = SimpleNamespace(domain='onlyonion.onion', federates=True, is_primary=True)
    refuse_a_federating_onion(onion_install)  # A site whose own SERVER_NAME is an onion still federates, over Tor.
    assert onion_install.federates is True


def test_the_table_takes_the_whole_width_and_long_names_wrap(app):
    """The modern UI's compatibility shell holds a classic page to a reading measure, which made this table scroll
    sideways. Its column opts out (classic-compat.css), and a long onion name wraps rather than widening the table."""
    client = app.test_client()
    login(client, _admin())
    client.post('/admin/domains', data=_form(csrf(app, client), domain='a' * 56 + '.onion'))
    page = client.get('/admin/domains').get_data(as_text=True)
    assert '<div class="col-12 m-compat-wide">' in page and 'col-md-10' not in page
    assert re.search(r'<td class="text-break">a{56}\.onion', page)
    compat = (Path(app.root_path) / 'static' / 'css' / 'modern' / 'classic-compat.css').read_text()
    assert '.m-compat-content:has(.m-compat-wide) { max-width: none; }' in compat
