"""A modlog entry is public when the domain it is about publishes its modlog, whichever domain the moderator is on.

A public entry is read on every domain, so one domain's `public_modlog` must not publish what was done about another's
members or communities: the holder of `edit domain settings` on it may turn it on.
"""
import pytest

from app import db
from app.models import ModLog, SiteDomain, default_config
from app.storefront import clear_domain_cache
from app.utils import add_to_modlog
from tests.factories import make_community, make_instance, make_user
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(admin_domain_branding_domains):
    """The shop publishes its modlog; the default domain and the onion do not."""
    domains = admin_domain_branding_domains
    db.session.get(SiteDomain, domains['shop'].id).config().public_modlog = True
    db.session.get(SiteDomain, domains['onion'].id).config().public_modlog = False
    default_config().public_modlog = False
    db.session.commit()
    clear_domain_cache()
    return domains


def published(app, domains, on, **about) -> bool:
    """Whether an entry written on domain `on` is public."""
    moderator = make_user(domains['instance'], f'mod{ModLog.query.count()}', local=True)
    db.session.commit()
    with request_on(app, domains[on]):
        add_to_modlog('ban_user', actor=moderator, reason='rude', **about)
    return ModLog.query.order_by(ModLog.id.desc()).first().public


@pytest.mark.parametrize('on', ['first', 'shop', 'onion'])
@pytest.mark.parametrize('home, public', [('first', False), ('shop', True), ('onion', False)])
def test_the_domain_it_is_about_decides(app, world, on, home, public):
    community = make_community('talk')
    community.site_domain_id = world[home].id
    member = make_user(world['instance'], 'member', local=True)
    member.site_domain_id = world[home].id
    db.session.commit()
    assert published(app, world, on, community=community) is public
    assert published(app, world, on, target_user=member) is public


@pytest.mark.parametrize('default_publishes', [True, False])
def test_the_default_domain_decides_for_what_is_no_domains(app, world, default_publishes):
    default_config().public_modlog = default_publishes
    remote = make_user(make_instance('elsewhere.example'), 'visitor')
    db.session.commit()
    clear_domain_cache()
    assert published(app, world, 'shop', target_user=remote) is default_publishes
