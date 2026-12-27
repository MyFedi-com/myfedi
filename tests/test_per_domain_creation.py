"""New local accounts and communities are created on their domain, with ActivityPub URLs built from it."""
import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g
from flask import session as flask_session
from flask_wtf.csrf import generate_csrf

from app import db
from app.auth.oauth_util import initialize_new_user
from app.auth.util import create_new_user, create_new_user_from_ldap
from app.activitypub.util import find_microblogging_community
from app.models import Community, Instance, Language, Role, RolePermission, Site, SiteDomain, User, role_grant, utcnow
from app.storefront import clear_domain_cache, primary_domain, domain_base_url, domain_by_id
from app.utils import finalize_user_setup
from app.local_only import community_local_only
from app.constants import SRC_API
from app.shared.community import make_community
from tests.factories import bearer, make_community as make_community_row, make_instance, make_user
from tests.test_shared_community_lifecycle import _api_input, _seed_und_language
from tests.test_admin_user_administration import _add_payload, _roles
from tests.test_community_lifecycle import _add_payload as _community_payload
from tests.test_community_lifecycle import able_to_create, csrf, login, url

pytestmark = pytest.mark.usefixtures('site')


def _form(name):
    return SimpleNamespace(user_name=SimpleNamespace(data=name), real_email=SimpleNamespace(data=f'{name}@example.com'),
                           password=SimpleNamespace(data='password123'), timezone=SimpleNamespace(data='UTC'))


def test_the_default_base_url_is_server_url_exactly(app, db_session, per_domain_creation_domains):
    assert domain_base_url(primary_domain()) == app.config['SERVER_URL']
    clear_domain_cache()
    db.session.query(SiteDomain).delete()
    db.session.commit()
    clear_domain_cache()
    assert domain_base_url(primary_domain()) == app.config['SERVER_URL']


def test_an_onion_base_url_is_its_scheme_and_host(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    assert domain_base_url(primary_domain()) == app.config['SERVER_URL']
    assert domain_base_url(domain_by_id(onion.id)) == 'http://abc.onion'


def test_registering_on_a_storefront_stamps_its_domain(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    with app.test_request_context(base_url='http://abc.onion'):
        app.preprocess_request()
        on_onion = create_new_user(_form('wakko'), '127.0.0.1', 'GB', 'token')
    with app.test_request_context(base_url=f'https://{default.domain}'):
        app.preprocess_request()
        on_default = create_new_user(_form('yakko'), '127.0.0.1', 'GB', 'token')
    assert on_onion.site_domain_id == onion.id
    assert on_default.site_domain_id == default.id


def test_a_primary_domain_user_gets_exactly_todays_urls(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    user = make_user(None, 'Dot', local=True)
    user.site_domain_id = default.id
    db.session.commit()
    finalize_user_setup(user)
    base = app.config['SERVER_URL']
    assert user.ap_profile_id == f'{base}/u/dot'
    assert user.ap_public_url == f'{base}/u/Dot'
    assert user.ap_inbox_url == f'{base}/u/dot/inbox'


def test_an_onion_user_gets_onion_urls(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    user = make_user(None, 'Dot', local=True)
    user.site_domain_id = onion.id
    db.session.commit()
    finalize_user_setup(user)
    assert user.ap_profile_id == 'http://abc.onion/u/dot'
    assert user.ap_public_url == 'http://abc.onion/u/Dot'
    assert user.ap_inbox_url == 'http://abc.onion/u/dot/inbox'


def test_an_admin_added_onion_user_gets_onion_urls(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    instance = db.session.get(Instance, 1)
    make_user(instance, 'founder', local=True)
    admin = make_user(instance, 'useradmin', local=True)
    admin.verified = True
    db.session.commit()
    roles = _roles()
    db.session.add(RolePermission(role_id=roles['Admin'].id, permission='administer all users'))
    db.session.execute(role_grant.insert().values(user_id=admin.id, role_id=roles['Admin'].id))
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/users/add', data=_add_payload(token, site_domain=str(onion.id)),
                    content_type='multipart/form-data')
    user = User.query.filter_by(user_name='newbie').one()
    assert user.site_domain_id == onion.id
    assert user.ap_profile_id == 'http://abc.onion/u/newbie'
    assert user.ap_inbox_url == 'http://abc.onion/u/newbie/inbox'


def test_an_admin_added_user_defaults_to_the_primary_domain(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    instance = db.session.get(Instance, 1)
    make_user(instance, 'founder', local=True)
    admin = make_user(instance, 'useradmin', local=True)
    admin.verified = True
    db.session.commit()
    roles = _roles()
    db.session.add(RolePermission(role_id=roles['Admin'].id, permission='administer all users'))
    db.session.execute(role_grant.insert().values(user_id=admin.id, role_id=roles['Admin'].id))
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/users/add', data=_add_payload(token), content_type='multipart/form-data')
    user = User.query.filter_by(user_name='newbie').one()
    assert user.site_domain_id == default.id
    assert user.ap_profile_id == f"{app.config['SERVER_URL']}/u/newbie"


def test_ldap_and_oauth_users_belong_to_the_primary_domain(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    with app.test_request_context(base_url='http://abc.onion'):
        app.preprocess_request()
        ldap_user = create_new_user_from_ldap('ldapper', 'ldapper@example.com', 'password123', '127.0.0.1')
        with patch('app.auth.oauth_util.finalize_user_setup'):
            oauth_user = initialize_new_user('newcomer@example.com', 'New', 'google_oauth_id', {'id': 'r1'},
                                             '127.0.0.1', 'GB')
    assert ldap_user.site_domain_id == default.id
    assert oauth_user.site_domain_id == default.id


def test_the_microblogs_community_belongs_to_the_primary_domain(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    make_user(db.session.get(Instance, 1), 'founder', local=True)
    community = find_microblogging_community()
    assert community.site_domain_id == default.id
    assert community.ap_profile_id == f"{app.config['SERVER_URL']}/c/microblogs"
    assert community.ap_domain == app.config['SERVER_NAME']


def _create(app, user, host, **overrides):
    """Create a community as `user`, over a request addressed to `host`."""
    base_url = f'http://{host}'
    client = app.test_client()
    g.pop('_login_user', None)   # g outlives a request here and holds the previous user
    with app.test_request_context():
        g.pop('csrf_token', None)   # generate_csrf caches in g, which the app context keeps between calls
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction(base_url=base_url) as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
        session['csrf_token'] = raw
    with patch('app.community.routes.render_template', return_value='rendered'):
        with patch('app.community.routes.task_selector'):
            client.post(url(app, 'community.add_local'), data=_community_payload(token, **overrides),
                        content_type='multipart/form-data', base_url=base_url)
    return Community.query.filter(db.func.lower(Community.name) == overrides['url'].lower()).first()


def test_a_community_belongs_to_the_domain_it_is_created_on(app, creators, per_domain_creation_domains):
    """Whatever their own home domain is, a member who creates a community on another of our domains makes it that
    domain's.
    """
    default, onion = per_domain_creation_domains
    founder, other = creators
    base = app.config['SERVER_URL']

    made = _create(app, founder, 'abc.onion', url='hidden')   # a default-domain member, on the onion
    assert made.site_domain_id == onion.id
    assert made.ap_profile_id == 'http://abc.onion/c/hidden'
    assert made.ap_public_url == 'http://abc.onion/c/hidden'
    assert made.ap_moderators_url == 'http://abc.onion/c/hidden/moderators'
    assert made.ap_domain == 'abc.onion'
    assert made.user_id == founder.id

    made = _create(app, other, default.domain, url='clearnet')   # an onion member, on the primary domain
    assert made.site_domain_id == default.id
    assert made.ap_profile_id == f'{base}/c/clearnet'
    assert made.ap_public_url == f'{base}/c/clearnet'
    assert made.ap_followers_url == f'{base}/c/clearnet/followers'
    assert made.ap_domain == app.config['SERVER_NAME']


def test_a_community_created_on_a_local_only_domain_is_local_only(app, creators, per_domain_creation_domains):
    """It is local-only by its domain; the creator's own federating home does not make it federate."""
    founder, _other = creators
    made = _create(app, founder, 'abc.onion', url='hidden')
    assert community_local_only(made) is True
    made = _create(app, founder, per_domain_creation_domains[0].domain, url='clearnet')
    assert community_local_only(made) is False


def _api_creator(name, domain):
    user = make_user(db.session.get(Instance, 1), name, local=True, with_keys=True)
    user.site_domain_id = domain.id
    user.created = utcnow() - timedelta(days=2)   # old enough to create a community
    db.session.commit()
    return user


def _make_over(app, host, name, user):
    """The API's make_community, over a request addressed to `host`."""
    with app.test_request_context(base_url=f'http://{host}'):
        app.preprocess_request()
        _user_id, community_id = make_community(_api_input(name=name), SRC_API, bearer(user))
    return db.session.get(Community, community_id)


def test_the_api_makes_a_community_on_the_domain_it_is_asked_on(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    make_user(db.session.get(Instance, 1), 'founder', local=True)
    _seed_und_language()
    onionite, clearnetter = _api_creator('onionite', onion), _api_creator('clearnetter', default)

    community = _make_over(app, 'abc.onion', 'hidden', clearnetter)
    assert community.site_domain_id == onion.id
    assert community.ap_profile_id == 'http://abc.onion/c/hidden'
    assert community.ap_public_url == 'http://abc.onion/c/hidden'
    assert community.ap_followers_url == 'http://abc.onion/c/hidden/followers'
    assert community.ap_domain == 'abc.onion'

    community = _make_over(app, default.domain, 'clearnet', onionite)
    assert community.site_domain_id == default.id
    assert community.ap_profile_id == f"{app.config['SERVER_URL']}/c/clearnet"


def test_the_api_refuses_a_name_taken_on_the_domain_it_is_asked_on(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    make_user(db.session.get(Instance, 1), 'founder', local=True)
    _seed_und_language()
    clearnetter = _api_creator('clearnetter', default)
    _make_over(app, 'abc.onion', 'hidden', clearnetter)
    with pytest.raises(Exception, match='community with that name already exists'):
        _make_over(app, 'abc.onion', 'Hidden', clearnetter)
    assert _make_over(app, default.domain, 'hidden', clearnetter).site_domain_id == default.id


def test_add_local_takes_a_name_only_once_on_the_domain_it_is_created_on(app, creators,
                                                                         per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    founder, other = creators

    def named(name):
        return sorted(c.site_domain_id for c in Community.query.filter(db.func.lower(Community.name) == name))

    _create(app, founder, 'abc.onion', url='shared_name')
    assert named('shared_name') == [onion.id]
    _create(app, other, 'abc.onion', url='Shared_Name')   # taken there, whoever asks
    assert named('shared_name') == [onion.id]
    _create(app, other, default.domain, url='SHARED_NAME')   # free on the primary domain
    assert named('shared_name') == sorted([default.id, onion.id])


def test_an_admin_added_user_cannot_take_a_community_name_of_its_own_domain(app, db_session, per_domain_creation_domains):
    default, onion = per_domain_creation_domains
    instance = db.session.get(Instance, 1)
    make_user(instance, 'founder', local=True)
    admin = make_user(instance, 'useradmin', local=True)
    admin.verified = True
    make_community_row('pets')
    db.session.commit()
    roles = _roles()
    db.session.add(RolePermission(role_id=roles['Admin'].id, permission='administer all users'))
    db.session.execute(role_grant.insert().values(user_id=admin.id, role_id=roles['Admin'].id))
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)
    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/users/add', data=_add_payload(token, user_name='Pets', site_domain=str(default.id)),
                    content_type='multipart/form-data')
        assert User.query.filter_by(user_name='Pets').count() == 0
        client.post('/admin/users/add', data=_add_payload(token, user_name='Pets', site_domain=str(onion.id)),
                    content_type='multipart/form-data')
    assert User.query.filter_by(user_name='Pets', site_domain_id=onion.id).count() == 1


AP = {'Accept': 'application/activity+json'}


def test_a_storefront_home_community_and_user_resolve_by_name(app, creators, per_domain_creation_domains):
    """On a federating storefront, because the onion's rows are local-only and answer an ActivityPub request with a 404
    (tests/test_local_only_invisible.py).
    """
    founder, other = creators
    shop = SiteDomain(domain='shop.example', federates=True)
    db.session.add(shop)
    db.session.commit()
    clear_domain_cache()
    other.site_domain_id = shop.id
    db.session.commit()
    assert _create(app, other, 'shop.example', url='hidden').site_domain_id == shop.id
    other.ap_profile_id = 'https://shop.example/u/onionite'
    db.session.commit()
    client = app.test_client()
    response = client.get('/c/hidden', headers={**AP, 'Host': 'shop.example'})
    assert response.status_code == 200
    assert response.json['preferredUsername'] == 'hidden'
    assert client.get('/c/Hidden', headers={**AP, 'Host': 'shop.example'}).status_code == 200
    assert client.get('/u/onionite', headers={**AP, 'Host': 'shop.example'}).status_code == 200


def test_a_primary_domain_community_document_is_unchanged(app, creators, per_domain_creation_domains):
    founder, other = creators
    made = _create(app, founder, 'default.example', url='clearnet')
    response = app.test_client().get('/c/clearnet', headers={**AP, 'Host': 'default.example'})
    assert response.status_code == 200
    assert response.json['id'] == f"{app.config['SERVER_URL']}/c/clearnet" == made.ap_profile_id
    # A bare name is the storefront's own, and the onion has no `clearnet`.
    assert app.test_client().get('/c/clearnet', headers={**AP, 'Host': 'abc.onion'}).status_code == 404
