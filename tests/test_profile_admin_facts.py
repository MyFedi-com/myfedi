"""The administration facts on a profile page: the account's IP address and country, its referrer and its reputation.
Both profile templates show them only to someone who may administer that account. Coverage does not measure Jinja, so a
loosened check in a template shows only when a test renders the page.

The account's home is domain X. A visitor, a member, and a holder of 'administer all users' on domain Y see none of the
facts; a holder of it on X and an Admin see all of them, in both UIs.
"""
import re

import pytest

from app import db
from app.models import Role, RolePermission, SiteDomain, role_grant
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import admin_role, grant_role, limit_role, make_instance, make_user
from tests.test_modern_ui import configure

pytestmark = pytest.mark.usefixtures('site')

IP = '203.0.113.7'
COUNTRY = 'ZZ'
REFERRER = 'https://referrer.example/landing-page'
REPUTATION = 4321

# Text only the facts block emits (the labels and the values)
FACTS = [IP, REFERRER, 'IP and country code', 'Referer', str(REPUTATION)]


def shows(page, fact):
    """Whether `page` has `fact` by itself, not as part of a longer word or number: a stylesheet's address carries its
    modification time (`?changed=1798343452.4321914`), whose digits may hold the reputation's."""
    return re.search(rf'(?<![\w.]){re.escape(fact)}(?!\w)', page) is not None


@pytest.fixture
def world(app, db_session):
    """Domains X and Y, and an account on X that has all of the facts."""
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    x = SiteDomain(domain='x.facts.example', scheme='https', federates=True)
    y = SiteDomain(domain='y.facts.example', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()
    target = make_user(local, 'target', local=True)
    target.site_domain_id = x.id
    target.ip_address, target.ip_address_country, target.referrer = IP, COUNTRY, REFERRER
    target.reputation = REPUTATION
    db.session.commit()
    yield type('World', (), dict(app=app, local=local, founder=founder, x=x, y=y, target=target))
    clear_domain_cache()


def holder(world, name, domain=None):
    """A holder of 'administer all users' on `domain` (instance-wide for None)."""
    user = make_user(world.local, name, local=True)
    user.verified = True
    role = Role(name=f'role-{name}')
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission='administer all users'))
    db.session.commit()
    if domain is not None:
        limit_role(role, domain)
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return user


def viewer(world, kind):
    """The account that `kind` names, or None for a visitor."""
    if kind == 'visitor':
        return None
    if kind == 'member':
        member = make_user(world.local, 'member', local=True)
        member.verified = True
        db.session.commit()
        return member
    if kind == 'holder on Y':
        return holder(world, 'yholder', world.y)
    if kind == 'holder on X':
        return holder(world, 'xholder', world.x)
    admin = make_user(world.local, 'theadmin', local=True)
    admin.verified = True
    grant_role(admin, admin_role())
    return admin


def profile(world, ui, kind):
    """The HTML of the account's profile page in `ui`, as `kind` sees it."""
    configure(default_ui=ui)
    user = viewer(world, kind)
    forget_login()
    client = world.app.test_client()
    if user is not None:
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
            session['_fresh'] = True
    response = client.get(f'/u/{world.target.link()}')
    assert response.status_code == 200, (ui, kind, response.status_code, response.headers.get('Location'))
    return response.get_data(as_text=True)


@pytest.mark.parametrize('ui', ['classic', 'modern'])
@pytest.mark.parametrize('kind', ['visitor', 'member', 'holder on Y'])
def test_the_facts_are_hidden_from_who_may_not_administer_the_account(world, ui, kind):
    page = profile(world, ui, kind)
    assert [fact for fact in FACTS if shows(page, fact)] == []
    assert 'm-admin-facts' not in page


@pytest.mark.parametrize('ui', ['classic', 'modern'])
@pytest.mark.parametrize('kind', ['holder on X', 'Admin'])
def test_the_facts_are_shown_to_who_administers_the_accounts_domain(world, ui, kind):
    page = profile(world, ui, kind)
    assert [fact for fact in FACTS if not shows(page, fact)] == []
    assert f'{IP} ({COUNTRY})' in page
    assert ('m-admin-facts' in page) == (ui == 'modern')   # the right template rendered
