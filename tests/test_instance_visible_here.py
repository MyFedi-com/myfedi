"""A domain that does not federate, such as an onion address, is hidden from the server's other domains, so that nothing
public links the two. Its instance is left out of their lists and modlog, and its instance pages answer 404 there. On
the domain itself it is shown.

A hosted domain that does federate (SHOP) is listed everywhere, but not as "federated", because it is not another
server.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import Instance, ModLog, Site
from app.storefront import hidden_instance_ids, instance_visible_here
from tests.conftest import forget_login
from tests.factories import bearer, grant_permission, make_instance, make_post
from tests.test_per_domain_ap_routes import SHOP, onion_proxy
from tests.test_per_domain_html_routes import BASE, Visitor
from tests.two_domains import FIRST, ONION, primary_request, onion_request

pytestmark = pytest.mark.usefixtures('site')

PEER = 'peer.example'
HOSTS = {**BASE, SHOP: f'https://{SHOP}'}


def get(app, path, host=FIRST, user=None):
    forget_login()
    if user is not None:
        return Visitor(app, user, host).get(path)
    return app.test_client().get(path, base_url=HOSTS[host])


def test_the_onion_row_is_hidden_everywhere_but_on_the_onion(app, instance_visible_here_scene):
    with primary_request(app):
        assert hidden_instance_ids() == {instance_visible_here_scene.onion_row.id}
        assert not instance_visible_here(instance_visible_here_scene.onion_row.id)
        assert instance_visible_here(1) and instance_visible_here(instance_visible_here_scene.shop_row.id) and instance_visible_here(instance_visible_here_scene.peer.id)
    with onion_request(app):
        assert hidden_instance_ids() == set()
        assert instance_visible_here(instance_visible_here_scene.onion_row.id)
    assert not instance_visible_here(instance_visible_here_scene.onion_row.id)   # outside a request the storefront is the default


@pytest.mark.parametrize('signed_in', [False, True])
@pytest.mark.parametrize('query', ['', '?search=onion', '?filters=online', '?filters=trusted'])
def test_default_domains_instance_list_names_no_onion(app, instance_visible_here_scene, signed_in, query):
    instance_visible_here_scene.onion_row.trusted = instance_visible_here_scene.peer.trusted = True
    db.session.commit()
    response = get(app, f'/instances{query}', user=instance_visible_here_scene.first_bob if signed_in else None)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert ONION not in body
    if 'search' not in query:
        assert PEER in body


def test_the_onions_instance_list_shows_it_as_a_sister(app, instance_visible_here_scene):
    body = get(app, '/instances', host=ONION, user=instance_visible_here_scene.onion_bob).get_data(as_text=True)
    assert ONION in body and FIRST in body and PEER in body


def test_a_federating_sister_is_listed_but_not_as_federated(app, instance_visible_here_scene):
    assert SHOP in get(app, '/instances').get_data(as_text=True)
    federated = get(app, '/instances?filters=federated').get_data(as_text=True)
    assert PEER in federated
    assert SHOP not in federated and ONION not in federated


@pytest.mark.parametrize('signed_in', [False, True])
def test_default_domains_federated_instances_apis_name_no_onion(app, instance_visible_here_scene, monkeypatch, signed_in):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    lemmy = get(app, '/api/v3/federated_instances', user=instance_visible_here_scene.first_bob if signed_in else None)
    forget_login()
    headers = {'Authorization': bearer(instance_visible_here_scene.first_bob)} if signed_in else {}
    alpha = app.test_client().get('/api/alpha/federated_instances', base_url=HOSTS[FIRST], headers=headers)
    for response in (lemmy, alpha):
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert PEER in body
        assert ONION not in body


@pytest.mark.parametrize('signed_in', [False, True])
@pytest.mark.parametrize('suffix', ['', '/people', '/posts'])
def test_the_onions_instance_pages_are_not_found_on_first(app, instance_visible_here_scene, signed_in, suffix):
    response = get(app, f'/instance/{ONION}{suffix}', user=instance_visible_here_scene.first_bob if signed_in else None)
    assert response.status_code == 404
    assert ONION not in response.get_data(as_text=True)


@pytest.mark.parametrize('suffix', ['', '/people', '/posts'])
def test_the_onions_instance_pages_render_on_the_onion(app, instance_visible_here_scene, suffix):
    response = get(app, f'/instance/{ONION}{suffix}', host=ONION, user=instance_visible_here_scene.onion_bob)
    assert response.status_code == 200
    assert ONION in response.get_data(as_text=True)


@pytest.mark.parametrize('suffix', ['', '/people', '/posts'])
def test_a_federating_sisters_and_a_peers_instance_pages_render_on_first(app, instance_visible_here_scene, suffix):
    for domain in (SHOP, PEER):
        response = get(app, f'/instance/{domain}{suffix}')
        assert response.status_code == 200
        assert domain in response.get_data(as_text=True)


@pytest.mark.parametrize('signed_in', [False, True])
def test_default_domains_modlog_names_no_onion(app, instance_visible_here_scene, signed_in):
    """The entry is by an admin of the onion. It is left out for every reader, admins too."""
    db.session.add(ModLog(user_id=instance_visible_here_scene.onion_bob.id, action='ban_user', link='u/somebody', public=True, type='admin'))
    db.session.commit()
    response = get(app, '/modlog', user=instance_visible_here_scene.first_bob if signed_in else None)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert ' admin' not in body and 'somebody' not in body
    assert ONION not in body


def test_the_onions_modlog_names_its_own_instance(app, instance_visible_here_scene):
    db.session.add(ModLog(user_id=instance_visible_here_scene.onion_bob.id, action='ban_user', link='u/somebody', public=True, type='admin'))
    db.session.commit()
    assert f'{ONION} admin' in get(app, '/modlog', host=ONION, user=instance_visible_here_scene.onion_bob).get_data(as_text=True)


def test_default_domains_admin_instance_list_names_no_onion(app, instance_visible_here_scene):
    """Admins get a 404 from its edit page here as well."""
    grant_permission(instance_visible_here_scene.first_bob, 'change instance settings')
    g.admin_ids = []
    for query in ('', '?search=onion', '?filter=online'):
        response = get(app, f'/admin/instances{query}', user=instance_visible_here_scene.first_bob)
        assert response.status_code == 200
        assert ONION not in response.get_data(as_text=True), query
    assert PEER in get(app, '/admin/instances', user=instance_visible_here_scene.first_bob).get_data(as_text=True)