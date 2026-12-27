"""Who /about calls the site's moderators, and the API's site document lists beside its admins: the holders of the
roles an admin marked `listed_on_about`, and no others.

Listing a role publicly once did both, so a badge role that a subscription tier carries (a supporter's badge) put every
subscriber in "It is moderated by" and in the API's admins. The two are separate settings now: `listed_publicly` puts
the role's name on its holders' profiles, `listed_on_about` names its holders as the site's staff (spec
2026-11-03-rbac-design.md, Public display of roles).
"""
import importlib.util
import re
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app import db
from app.models import Role, Site, role_grant
from app.tables.payments import Offer
from app.roles import create_role, update_role
from tests.factories import admin_role, grant_role, make_instance, make_user, staff_role

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def people(app, db_session):
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1
    holder = make_user(instance, 'holder', local=True)
    holder.verified = True
    db.session.commit()
    return app.test_client(), founder, holder


def role(name, *, listed=False, about=False):
    made = Role(name=name, listed_publicly=listed, listed_on_about=about)
    db.session.add(made)
    db.session.commit()
    return made


def moderated_by(client):
    page = client.get('/about').get_data(as_text=True)
    line = next((line for line in page.splitlines() if 'It is moderated by' in line), '')
    return re.findall(r'<a href="/u/[^"]+">([^<]+)</a>', line)


def test_a_badge_role_does_not_make_its_holders_moderators(people):
    """The bug: a supporter badge, listed publicly, named its holders as moderators and as the API's admins."""
    client, _, holder = people
    supporter = role('Supporter', listed=True)
    grant_role(holder, supporter)
    assert holder.listed_role_names() == ['Supporter']   # the badge still shows on the profile
    assert moderated_by(client) == []
    assert Site.listed_role_holders() == []


def test_a_tier_role_does_not_make_subscribers_moderators(people):
    """As the bug was seen: the role came to the member by their subscription."""
    client, _, holder = people
    supporter = role('Supporter', listed=True)
    db.session.execute(role_grant.insert().values(user_id=holder.id, role_id=supporter.id, via_tier=True))
    db.session.commit()
    assert holder.listed_role_names() == ['Supporter']
    assert moderated_by(client) == []


def test_a_role_listed_on_about_names_its_holders_there(people):
    client, _, holder = people
    grant_role(holder, role('Helpers', about=True))   # not on profiles: the two settings are independent
    assert holder.listed_role_names() == []
    assert moderated_by(client) == ['holder']
    assert [user.id for user in Site.listed_role_holders()] == [holder.id]


def test_the_api_site_document_lists_only_the_about_roles_holders(app, lemmy_v4):
    from tests.lemmy_v4_client import call
    holder, other = make_user(None, 'aboutholder', local=True), make_user(None, 'aboutsupporter', local=True)
    grant_role(holder, role('Helpers', about=True))
    grant_role(other, role('Supporter', listed=True))
    listed = [view['person']['id'] for view in call(lemmy_v4, 'get', '/site', headers={},
                                                    model='GetSiteResponse')['admins']]
    assert holder.id in listed and other.id not in listed


def test_the_seeded_staff_role_is_listed_on_about(people):
    from app.roles import seed_default_roles
    Role.query.delete()
    db.session.commit()
    roles = seed_default_roles()
    db.session.commit()
    assert roles['Staff'].listed_on_about is True and roles['Admin'].listed_on_about is False


def test_the_test_factorys_staff_role_is_listed_on_about(people):
    client, _, holder = people
    grant_role(holder, staff_role())
    assert moderated_by(client) == ['holder']


def test_create_and_update_set_the_setting(people):
    _, founder, _ = people
    grant_role(founder, admin_role())
    made = create_role(founder, 'Helpers', '', False, {}, listed_on_about=True)
    assert made.listed_on_about is True
    assert create_role(founder, 'Greeters', '', False, {}).listed_on_about is False
    update_role(founder, made, 'Helpers', '', False, {})   # not given: kept
    assert made.listed_on_about is True
    update_role(founder, made, 'Helpers', '', False, {}, listed_on_about=False)
    assert made.listed_on_about is False


# --------------------------------------------------------------------------
# Migration: the setting starts on for each role listed publicly that no tier carries
# --------------------------------------------------------------------------

def load():
    path = next(Path(__file__).parent.parent.glob('migrations/versions/*_role_listed_on_about.py'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_the_migration_lists_on_about_each_listed_role_no_tier_carries(people):
    staff, badge, quiet = role('Staff', listed=True), role('Supporter', listed=True), role('Quiet')
    tier = Offer(provider_kind='btcpay', kind='subscription', title='Tier 1', offer_group='tiers', amount_minor=500,
                 currency='usd', interval='month')
    db.session.add(tier)
    db.session.commit()
    db.session.execute(text('INSERT INTO offer_role (offer_id, role_id) VALUES (:o, :r)'),
                       {'o': tier.id, 'r': badge.id})
    ids = staff.id, badge.id, quiet.id
    migration = load()
    try:
        with Operations.context(MigrationContext.configure(db.session.connection())):
            migration.downgrade()
            columns = db.session.execute(text("SELECT column_name FROM information_schema.columns "
                                              "WHERE table_name = 'role'")).scalars().all()
            assert 'listed_on_about' not in columns
            migration.upgrade()
        rows = dict(db.session.execute(text('SELECT id, listed_on_about FROM role WHERE id IN :ids')
                                       .bindparams(ids=ids)).all())
        assert [rows[i] for i in ids] == [True, False, False]
    finally:
        db.session.rollback()


# --------------------------------------------------------------------------
# Admin pages
# --------------------------------------------------------------------------

@pytest.fixture
def admin_client(app, people):
    from tests.test_role_admin_routes import csrf, login
    client, founder, holder = people
    boss = make_user(holder.instance, 'boss', local=True)
    boss.verified = True
    db.session.commit()
    grant_role(boss, admin_role())
    login(client, boss)
    return client, csrf(app, client)


def ticked(body):
    """Whether the form's "named as moderators" box is ticked."""
    box = re.search(r'<input[^>]*name="listed_on_about"[^>]*>', body)
    return box is not None and ' checked' in box.group(0)


def test_the_form_creates_edits_and_duplicates_the_setting(admin_client):
    client, token = admin_client
    client.post('/admin/roles/new', data={'csrf_token': token, 'name': 'Helpers', 'listed_on_about': 'y'})
    made = Role.query.filter_by(name='Helpers').one()
    assert made.listed_on_about is True
    form = client.get(f'/admin/roles/{made.id}/edit').get_data(as_text=True)
    assert ticked(form)
    copy = client.get(f'/admin/roles/new?from={made.id}').get_data(as_text=True)
    assert ticked(copy)
    client.post(f'/admin/roles/{made.id}/edit', data={'csrf_token': token, 'name': 'Helpers'})
    db.session.refresh(made)
    assert made.listed_on_about is False


def test_the_role_page_and_list_say_whether_holders_are_named_as_moderators(admin_client):
    client, _ = admin_client
    named, quiet = role('Helpers', about=True), role('Quiet')
    assert "Its holders are named as the site's moderators" in client.get(f'/admin/roles/{named.id}').get_data(
        as_text=True)
    assert 'Its holders are not named as moderators' in client.get(f'/admin/roles/{quiet.id}').get_data(as_text=True)
    listing = client.get('/admin/roles').get_data(as_text=True)
    assert 'Named as moderators' in listing
