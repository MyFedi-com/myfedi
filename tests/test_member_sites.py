"""Member sites (app/member_sites.py): linking a hosted domain to a member whose subscription includes a site, what that
lets them do, how it ends, and the admin pages for it (app/admin/member_site_routes.py)."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from bs4 import BeautifulSoup
from flask import g
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from werkzeug.routing import AnyConverter, IntegerConverter

from app import db
from app.domain_config import default_change
from app.member_sites import SITE_OWNER_PERMISSIONS, SiteRefused, domain_refusal, link_site, offer_site_changed, unlink_site
from app.models import CommunityDeletion, ModLog, Role, RoleGrant, RolePermission, Site, SiteDomain, User, default_config, utcnow
from app.payments.core import apply_event
from app.payments.events import SubscriptionEnded, SubscriptionStarted
from app.permissions import BY_NAME, ROLE_PERMISSIONS, SCOPABLE_PERMISSIONS, holds_any_grant, holds_given_grant, \
    holds_staff_grant, may_act_on_user, shown_as_admin_ids, user_access
from app.roles import RoleError, delete_role, describe_scopes, grant_role, may_attach, may_manage_offer, permission_scopes, \
    remove_expired_grants, set_offer_roles, update_role
from app.storefront import clear_domain_cache
from app.tables.member_sites import ACTIVE, FROZEN, KEPT, MemberSite
from app.tables.payments import Offer, PromoCode
from app.tier_roles import sync_tier_roles
from app.utils import roles_with
from tests.conftest import forget_login
from tests.factories import grant_permission, limit_role, make_admin, make_community, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_branding import load_migration

SITE = 'club.example'
UIS = pytest.mark.parametrize('ui', ['classic', 'modern'])

# Why the owner of a member site is given none of these, though each can be limited to a domain
REFUSED = {
    'manage theme code': 'templates run on the server with its secrets',
    'manage domain connected accounts': 'holds the secrets of apps that members sign in to',
    'approve registrations': 'shows email addresses, and an owner only opens or closes registration',
    'administer all users': 'adds accounts that never pay, and shows email addresses',
    'ban users': 'locks out somebody who pays the instance',
    'manage users': 'deletes the account of somebody who pays the instance',
    'view user details': 'shows which accounts share an IP address',
}


@pytest.fixture
def env(app, api_baseline):
    """A primary domain, a domain to run, a tier that includes a site and one that does not, an admin and a member."""
    g.admin_ids = []
    db.session.get(Site, 1).private_instance = False
    gold, basic = (Offer(provider_kind='btcpay', kind='subscription', title=title, offer_group='tiers', amount_minor=500,
                         currency='usd', interval='month', includes_site=site)
                   for title, site in (('Gold', True), ('Basic', False)))
    home = SiteDomain(domain='test.piefed.local', scheme='https', federates=True, is_primary=True)
    club = SiteDomain(domain=SITE, scheme='https', federates=True)
    other = SiteDomain(domain='other.example', scheme='https', federates=True)
    db.session.add_all([gold, basic, home, club, other])
    db.session.commit()
    clear_domain_cache()

    def person(name):
        user = make_user(api_baseline.instance_local, name, local=True)
        user.verified = True
        db.session.commit()
        return user

    yield SimpleNamespace(app=app, gold=gold, basic=basic, home=home, club=club, other=other, person=person,
                          admin=make_admin(person('boss')), member=person('member'))
    clear_domain_cache()


def start(user, offer, reference='sub_1'):
    apply_event('btcpay', f'start-{reference}', [SubscriptionStarted(reference, user.id, offer.id)])


def end(reference='sub_1'):
    apply_event('btcpay', f'end-{reference}', [SubscriptionEnded(reference)])


@pytest.fixture
def owner(env):
    """The member, running the club."""
    start(env.member, env.gold)
    link_site(env.admin, env.member, env.club)
    return env.member


def runs(user, domain, permission='edit domain branding'):
    return user_access(permission, user.id, on=domain)


def actions(name):
    return [(row.user_id, row.target_user_id, row.reason)
            for row in ModLog.query.filter_by(action=name).order_by(ModLog.id)]


def refused(call, *args):
    with pytest.raises((SiteRefused, RoleError)) as why:
        call(*args)
    return str(why.value)


class TestThePowers:
    def test_every_permission_is_given_or_refused(self):
        """A permission added to the catalogue fails this until somebody decides whether an owner gets it."""
        assert set(SITE_OWNER_PERMISSIONS) | set(REFUSED) == set(SCOPABLE_PERMISSIONS)
        assert not set(SITE_OWNER_PERMISSIONS) & set(REFUSED)

    def test_the_owner_has_them_on_their_domain_alone(self, env, owner):
        for permission in ROLE_PERMISSIONS:
            assert runs(owner, env.club, permission) == (permission in SITE_OWNER_PERMISSIONS), permission
            assert not runs(owner, env.other, permission) and not user_access(permission, owner.id), permission

    def test_members_see_who_runs_the_site(self, env, owner):
        assert shown_as_admin_ids(env.club.id) == [owner.id] and owner.id not in shown_as_admin_ids(env.other.id)

    def test_the_role_is_not_shown_on_the_profile(self, owner):
        assert owner.listed_role_names() == []


class TestLinking:
    def test_it_grants_the_sites_role_and_is_logged(self, env, owner):
        site = MemberSite.query.one()
        assert (site.owner_id, site.site_domain_id, site.state, site.own_name) == (owner.id, env.club.id, ACTIVE, False)
        grant = RoleGrant.query.filter_by(user_id=owner.id).one()
        assert (grant.role_id, grant.via_tier, grant.expires_at) == (site.role_id, True, None)
        assert actions('link_site') == [(env.admin.id, owner.id, SITE)]
        assert [reason for _by, _to, reason in actions('grant_role')] == \
            [f'Owner of {SITE} (through the subscription Gold)']

    def test_a_name_the_member_brought_is_recorded(self, env):
        start(env.member, env.gold)
        assert link_site(env.admin, env.member, env.club, own_name=True).own_name is True

    def test_only_an_admin_may(self, env):
        start(env.member, env.gold)
        manager = env.person('manager')
        grant_permission(manager, 'manage domains')
        assert 'Only an admin' in refused(link_site, manager, env.member, env.club)
        assert MemberSite.query.count() == 0

    def test_the_primary_the_default_and_an_onion_domain_are_refused(self, env):
        start(env.member, env.gold)
        db.session.get(Site, 1).default_domain_id = env.other.id
        onion = SiteDomain(domain='a' * 56 + '.onion', scheme='http', federates=False, is_onion=True)
        db.session.add(onion)
        db.session.commit()
        for domain, why in ((env.home, 'primary'), (env.other, 'default'), (onion, 'onion')):
            assert why in refused(link_site, env.admin, env.member, domain)

    def test_a_member_has_one_site_and_a_domain_one_owner(self, env, owner):
        second = env.person('second')
        start(second, env.gold, 'sub_2')
        assert 'a member site already' in refused(link_site, env.admin, second, env.club)
        assert 'has a site already' in refused(link_site, env.admin, owner, env.other)

    def test_the_member_must_hold_a_tier_that_includes_a_site(self, env):
        assert 'no active subscription' in refused(link_site, env.admin, env.member, env.club)
        start(env.member, env.basic)
        assert 'no active subscription' in refused(link_site, env.admin, env.member, env.club)
        start(env.member, env.gold, 'sub_2')
        end('sub_2')
        assert 'no active subscription' in refused(link_site, env.admin, env.member, env.club)

    @pytest.mark.parametrize('flag', ['deleted', 'banned'])
    def test_an_account_not_in_good_standing_is_refused(self, env, flag):
        start(env.member, env.gold)
        setattr(env.member, flag, True)
        db.session.commit()
        assert 'good standing' in refused(link_site, env.admin, env.member, env.club)

    def test_two_admins_at_once_leave_one_site(self, env):
        start(env.member, env.gold)
        with patch('app.member_sites.sync_tier_roles', side_effect=IntegrityError('insert', {}, Exception())):
            assert 'just linked' in refused(link_site, env.admin, env.member, env.club)
        assert MemberSite.query.count() == 0 and Role.query.filter(Role.name.like('Owner of%')).count() == 0

    def test_a_site_whose_owner_is_gone_can_be_given_to_another(self, env, owner):
        MemberSite.query.one().owner_id = None
        db.session.commit()
        second = env.person('second')
        start(second, env.gold, 'sub_2')
        link_site(env.admin, second, env.club)
        db.session.expire_all()
        assert MemberSite.query.one().owner_id == second.id
        assert runs(second, env.club) and not runs(owner, env.club)

    def test_the_role_gets_a_name_that_is_free_and_fits(self, env):
        db.session.add_all([Role(name=f'owner of {SITE}'), Role(name=f'Owner of site {env.club.id}-1')])
        long = SiteDomain(domain='a' * 50 + '.example', scheme='https', federates=True)
        db.session.add(long)
        db.session.commit()
        second = env.person('second')
        start(env.member, env.gold)
        start(second, env.gold, 'sub_2')
        names = [db.session.get(Role, link_site(env.admin, user, domain).role_id).name
                 for user, domain in ((env.member, env.club), (second, long))]
        assert names == [f'Owner of site {env.club.id}-2', f'Owner of site {long.id}-1']


class TestHowItEnds:
    def test_it_goes_with_the_subscription_and_comes_back_with_it(self, env, owner):
        end()
        assert not runs(owner, env.club) and MemberSite.query.one().owner_id == owner.id
        remove_expired_grants()
        start(owner, env.gold, 'sub_2')
        assert runs(owner, env.club)

    def test_a_tier_without_a_site_does_not_give_it(self, env, owner):
        start(owner, env.basic, 'sub_2')   # the same group, so it replaces the first
        assert not runs(owner, env.club)

    def test_it_lasts_for_the_grace_where_the_members_domain_charges(self, env, owner):
        env.home.paid_membership, env.home.registration_offer_id, env.home.lapse_grace_days = True, env.gold.id, 3
        db.session.commit()
        clear_domain_cache()
        end()
        db.session.expire_all()
        assert runs(owner, env.club)
        assert RoleGrant.query.filter_by(user_id=owner.id).one().expires_at > utcnow()

    def test_a_tier_that_stops_including_a_site_ends_it(self, env, owner):
        env.gold.includes_site = False
        offer_site_changed(env.admin, env.gold)
        assert not runs(owner, env.club)

    @pytest.mark.parametrize('state, held', [(ACTIVE, True), (FROZEN, True), (KEPT, False)])
    def test_a_kept_site_is_not_its_members_to_run(self, env, owner, state, held):
        """Renewing gives a frozen site back, never a kept one."""
        RoleGrant.query.filter_by(user_id=owner.id).delete()
        MemberSite.query.one().state = state
        db.session.flush()
        sync_tier_roles(owner)
        db.session.commit()
        assert runs(owner, env.club) is held

    def test_unlinking_ends_it_at_once_and_removes_the_role(self, env, owner):
        site = MemberSite.query.one()
        role_id = site.role_id
        assert runs(owner, env.club)
        unlink_site(env.admin, site)
        assert not runs(owner, env.club) and MemberSite.query.count() == 0
        assert db.session.get(Role, role_id) is None and RolePermission.query.filter_by(role_id=role_id).count() == 0
        assert actions('unlink_site') == [(env.admin.id, owner.id, SITE)]

    def test_a_site_whose_owner_is_gone_can_be_unlinked(self, env, owner):
        MemberSite.query.one().owner_id = None
        db.session.commit()
        unlink_site(env.admin, MemberSite.query.one())
        assert not runs(owner, env.club) and actions('unlink_site') == [(env.admin.id, None, SITE)]

    def test_unlinking_needs_manage_domains(self, env, owner):
        assert 'may not unlink' in refused(unlink_site, owner, MemberSite.query.one())


class TestTheRole:
    def test_nobody_changes_deletes_or_grants_it(self, env, owner):
        role = db.session.get(Role, MemberSite.query.one().role_id)
        before = permission_scopes(role)
        for call in ((update_role, env.admin, role, 'Mine', '', False, {}), (delete_role, env.admin, role, True),
                     (grant_role, env.admin, env.person('friend'), role), (grant_role, env.admin, owner, role)):
            assert 'member site' in refused(*call)
        assert permission_scopes(role) == before and RoleGrant.query.filter_by(role_id=role.id).one().via_tier

    def test_it_cannot_be_put_on_a_tier(self, env, owner):
        role = db.session.get(Role, MemberSite.query.one().role_id)
        assert not may_attach(env.admin, role)
        assert refused(set_offer_roles, env.admin, env.basic, [role])

    def test_its_name_is_not_in_a_pages_footer(self, env, owner):
        """An owner reading it would learn who else has a site."""
        assert SITE not in roles_with('edit domain branding')

    def test_it_protects_its_holder_as_staff_but_only_from_other_holders_on_a_domain(self, env, owner):
        staffer = env.person('staffer')
        limit_role(grant_permission(staffer, 'ban users'), env.home)
        assert holds_staff_grant(owner.id) and not may_act_on_user(staffer, owner, 'ban users')
        assert may_act_on_user(env.admin, owner, 'ban users')
        # to other members they are a member like any other, whom they may block
        assert holds_any_grant(owner.id) and not holds_given_grant(owner.id)

    def test_who_is_staff(self, env):
        payer, given = env.person('payer'), env.person('given')
        tier_role = Role(name='Perk', permissions=[RolePermission(permission='exempt from upload limits')])
        db.session.add(tier_role)
        db.session.commit()
        set_offer_roles(env.admin, env.basic, [tier_role])
        start(payer, env.basic)
        grant_permission(given, 'view modlog')
        assert [holds_staff_grant(user_id) for user_id in (1, payer.id, given.id, env.member.id)] == \
            [True, False, True, False]


class TestTheDomain:
    def test_it_cannot_become_the_default_domain(self, env, owner):
        assert 'member site' in default_change(env.club).refusal
        assert default_change(env.other).refusal is None

    def test_a_domain_free_to_link_has_no_refusal(self, env):
        assert domain_refusal(env.club) is None


@pytest.fixture
def browser(env):
    """`browser(user)`: a signed-in client with `get` and `post`, on the primary domain."""
    def signed_in(user):
        g.pop('csrf_token', None)
        client = env.app.test_client()
        login(client, user)
        token = csrf(env.app, client)

        def ask(method, path, **data):
            forget_login()
            return getattr(client, method)(path, **({'data': {'csrf_token': token, **data}} if method == 'post' else {}))
        return SimpleNamespace(get=lambda path: ask('get', path), post=lambda path, **data: ask('post', path, **data))
    return signed_in


def use(ui):
    default_config().default_ui = ui
    db.session.commit()


def text_of(response):
    return ' '.join(BeautifulSoup(response.get_data(as_text=True), 'html.parser').get_text(' ').split())


@UIS
class TestTheDomainsPage:
    def test_an_admin_links_a_domain_and_takes_it_back(self, env, browser, ui):
        use(ui)
        start(env.member, env.gold)
        admin, path = browser(env.admin), f'/admin/domains/{env.club.id}/member'
        assert path in admin.get('/admin/domains').get_data(as_text=True)
        page = text_of(admin.get(path))
        assert all(name in page for name in SITE_OWNER_PERMISSIONS) and BY_NAME['ban users'].guards not in page
        assert admin.post(path, member='member', own_name='y').status_code == 302
        listed = admin.get('/admin/domains').get_data(as_text=True)
        assert f'{path}/unlink' in listed and f'{path}"' not in listed
        assert 'own name' in listed and '/u/member' in listed
        assert admin.post(f'{path}/unlink').status_code == 302
        assert MemberSite.query.count() == 0

    def test_refusals_are_shown_on_the_form(self, env, browser, ui):
        use(ui)
        admin, path = browser(env.admin), f'/admin/domains/{env.club.id}/member'
        assert 'no local account called "nobody"' in text_of(admin.post(path, member='nobody'))
        assert 'no active subscription' in text_of(admin.post(path, member='member'))
        assert 'primary domain' in text_of(admin.get(f'/admin/domains/{env.home.id}/member'))
        assert 'primary domain' in text_of(admin.post(f'/admin/domains/{env.home.id}/member', member='member'))

    def test_a_site_whose_owner_is_gone_says_so(self, env, owner, browser, ui):
        use(ui)
        MemberSite.query.one().owner_id = None
        db.session.commit()
        page = browser(env.admin).get('/admin/domains').get_data(as_text=True)
        assert 'Nobody: the account is gone' in page and f'/admin/domains/{env.club.id}/member"' in page

    def test_the_owner_sees_their_domain_and_not_who_runs_it(self, env, owner, browser, ui):
        use(ui)
        page = browser(owner).get('/admin/domains').get_data(as_text=True)
        assert SITE in page and 'other.example' not in page and 'Run by' not in page and '/member"' not in page.replace('/u/member"', '')

    def test_the_owner_is_told_nothing_of_the_server(self, env, owner, browser, ui):
        use(ui)
        assert 'Resource usage' not in text_of(browser(owner).get('/admin/'))
        assert 'Resource usage' in text_of(browser(env.admin).get('/admin/'))

    def test_the_role_pages_offer_no_change(self, env, owner, browser, ui):
        use(ui)
        role_id = MemberSite.query.one().role_id
        admin, path = browser(env.admin), f'/admin/roles/{role_id}'
        page = admin.get('/admin/roles').get_data(as_text=True)
        assert 'Member site' in page and f'{path}/edit' not in page and f'{path}/delete' not in page
        page = admin.get(path).get_data(as_text=True)
        assert 'id="site-role"' in page and f'{path}/edit' not in page and 'id="add-grant"' not in page
        for page in ('edit', 'delete'):
            assert admin.get(f'{path}/{page}').headers['Location'].endswith(path)
        # nor is it on offer elsewhere
        assert f'Owner of {SITE}' not in admin.get(f'/admin/payments/offers/{env.basic.id}/roles').get_data(as_text=True)
        assert f'Owner of {SITE}' not in admin.get(f'/admin/user/{env.member.id}/edit').get_data(as_text=True).split(
            'name="grant-role"')[-1].split('</select>')[0]


class TestWhoMayUseThePages:
    def test_linking_needs_admin_and_manage_domains(self, env, owner, browser):
        manager = env.person('manager')
        grant_permission(manager, 'manage domains')
        for user in (manager, owner):
            answer = browser(user).get(f'/admin/domains/{env.other.id}/member')
            assert answer.status_code == 302 and 'permission_denied' in answer.headers['Location']
        assert f'/admin/domains/{env.other.id}/member"' not in browser(manager).get('/admin/domains').get_data(as_text=True)

    def test_unlinking_needs_manage_domains(self, env, owner, browser):
        path = f'/admin/domains/{env.club.id}/member/unlink'
        assert 'permission_denied' in browser(owner).post(path).headers['Location']
        assert MemberSite.query.count() == 1
        manager = env.person('manager')
        grant_permission(manager, 'manage domains')
        browser(manager).post(path)
        assert MemberSite.query.count() == 0

    def test_a_post_without_its_token_changes_nothing(self, env, owner):
        client = env.app.test_client()
        login(client, env.admin)
        with patch.dict(env.app.config, WTF_CSRF_ENABLED=True):
            client.post(f'/admin/domains/{env.club.id}/member/unlink')
        assert MemberSite.query.count() == 1

    def test_a_domain_that_is_no_site_cannot_be_unlinked(self, env, browser):
        admin = browser(env.admin)
        assert admin.post(f'/admin/domains/{env.club.id}/member/unlink').status_code == 404
        assert admin.get('/admin/domains/99999/member').status_code == 404

    def test_a_members_domain_cannot_be_deleted(self, env, owner, browser):
        admin = browser(env.admin)
        admin.post(f'/admin/domains/{env.club.id}/delete')
        assert db.session.get(SiteDomain, env.club.id) is not None
        assert 'Unlink it from them first' in text_of(admin.get('/admin/domains'))


@UIS
class TestTheOffersForm:
    def form(self, offer, **changes):
        return {'title': offer.title, 'amount': '5.00', 'currency': 'USD', 'interval': 'month', 'offer_group': 'tiers',
                'position': '0', 'active': 'y', 'signup_domain_id': '0', **changes}

    def test_an_offer_starts_and_stops_including_a_site(self, env, owner, browser, ui):
        """Its members who run one lose and regain it with the save."""
        use(ui)
        admin, path = browser(env.admin), f'/admin/payments/offers/{env.gold.id}/edit'
        assert 'name="includes_site"' in admin.get(path).get_data(as_text=True)
        assert admin.post(path, **self.form(env.gold)).status_code == 302
        db.session.expire_all()
        assert not env.gold.includes_site and not runs(owner, env.club)
        assert admin.post(path, **self.form(env.gold, includes_site='y')).status_code == 302
        db.session.expire_all()
        assert env.gold.includes_site and runs(owner, env.club)

    def test_a_one_off_payment_cannot_include_one(self, env, browser, ui):
        use(ui)
        path = f'/admin/payments/offers/{env.basic.id}/edit'
        answer = browser(env.admin).post(path, **self.form(env.basic, interval='', includes_site='y'))
        assert 'Only a subscription can include a site.' in text_of(answer)
        db.session.expire_all()
        assert env.basic.kind == 'subscription' and not env.basic.includes_site


class TestAnOfferWithASiteIsAdmins:
    """Somebody who only manages payments could otherwise give a site's owner their powers back, or take them."""

    @pytest.fixture
    def treasurer(self, env):
        user = env.person('treasurer')
        grant_permission(user, 'manage monetization')
        return user

    def save(self, browser, user, offer, **changes):
        form = {'title': offer.title, 'amount': '5.00', 'currency': 'USD', 'interval': 'month', 'offer_group': 'tiers',
                'position': '0', 'active': 'y', 'signup_domain_id': '0', **changes}
        return browser(user).post(f'/admin/payments/offers/{offer.id}/edit', **form)

    def test_who_may_manage_it(self, env, treasurer):
        assert may_manage_offer(env.admin, env.gold) and not may_manage_offer(treasurer, env.gold)
        assert may_manage_offer(treasurer, env.basic)

    def test_a_payments_manager_cannot_switch_it(self, env, browser, treasurer):
        assert 'Only an admin can change this.' in text_of(self.save(browser, treasurer, env.basic, includes_site='y'))
        self.save(browser, treasurer, env.gold)
        db.session.expire_all()
        assert env.gold.includes_site and not env.basic.includes_site
        assert self.save(browser, treasurer, env.basic).status_code == 302   # the rest of another offer they may save

    def test_nor_hand_it_out(self, env, browser, treasurer, owner):
        end()
        assert not runs(owner, env.club)
        browser(treasurer).post(f'/admin/payments/complimentary/{owner.id}', offer_id=env.gold.id, months='1')
        browser(treasurer).post('/admin/payments/codes/add', offer_id=env.gold.id, periods='1', code='')
        assert not runs(owner, env.club) and PromoCode.query.count() == 0

    def test_their_codes_for_it_are_turned_off_and_the_change_is_logged(self, env, browser, treasurer):
        theirs = PromoCode(code='their-gift', kind='gift', offer_id=env.basic.id, periods=1, created_by=treasurer.id)
        ours = PromoCode(code='our-gift', kind='gift', offer_id=env.basic.id, periods=1, created_by=env.admin.id)
        db.session.add_all([theirs, ours])
        db.session.commit()
        self.save(browser, env.admin, env.basic, includes_site='y')
        db.session.expire_all()
        assert (theirs.active, ours.active) == (False, True)
        self.save(browser, env.admin, env.basic)
        self.save(browser, env.admin, env.basic)   # no change, no entry
        assert [reason for _by, _to, reason in actions('edit_offer_roles')] == \
            ['Basic: includes a site; 1 code(s) turned off', 'Basic: no longer includes a site']


def test_the_powers_are_described_for_the_log(env, owner):
    role = db.session.get(Role, MemberSite.query.one().role_id)
    assert f'silence users ({SITE})' in describe_scopes(permission_scopes(role))


def test_losing_the_account_leaves_the_site_without_an_owner(env, owner):
    ModLog.query.delete()
    db.session.commit()
    column = inspect(MemberSite).columns.owner_id
    assert [key.ondelete for key in column.foreign_keys] == ['SET NULL']
    assert User.query.join(MemberSite, MemberSite.owner_id == User.id).one() is owner


def test_the_migration_goes_up_and_down(env, owner):
    migration = load_migration('*_member_site.py')
    db.session.commit()
    connection = db.session.connection()

    def shape():
        found = inspect(connection)
        columns = {column['name']: column['nullable'] for column in found.get_columns('offer')}
        if not found.has_table('member_site'):
            return columns.get('includes_site'), None
        return columns.get('includes_site'), (
            [(column['name'], str(column['type']), column['nullable']) for column in found.get_columns('member_site')],
            sorted((key['constrained_columns'][0], key['name'], key['options'].get('ondelete'))
                   for key in found.get_foreign_keys('member_site')),
            sorted((key['name'], *key['column_names']) for key in found.get_unique_constraints('member_site')))

    with Operations.context(MigrationContext.configure(connection)):
        load_migration('d7b1f4a9c2e6_*.py').downgrade()   # the one after it, which adds columns
        made_by_the_models = shape()
        migration.downgrade()
        assert shape() == (None, None)
        assert connection.exec_driver_sql('SELECT count(*) FROM role_grant WHERE via_tier').scalar() == 0
        migration.upgrade()
        assert shape() == made_by_the_models
    db.session.rollback()


# Every admin page the owner of a member site may open. Any other must refuse them, so a new page that lets them in fails
# TestEveryAdminPage until somebody decides that it should. The lists show the owner their own domain's rows alone.
LISTS = {'admin_home', 'admin_domains', 'admin_communities', 'admin_communities_low_quality', 'admin_communities_no_topic',
         'admin_communities_unmoderated', 'admin_content', 'admin_hidden_posts'}
TO_SETTINGS = {'admin_domain_branding', 'admin_domain_settings', 'admin_domain_sidebar'}   # redirects to these with ?domain=
SETTINGS = {'admin_site', 'admin_misc', 'admin_sidebar', 'admin_themes'}
ONE_OBJECT = {'admin_community_edit', 'admin_community_delete'}
GET_MINE = LISTS | TO_SETTINGS | SETTINGS | ONE_OBJECT | {'admin_domain_themes'}
# a page of settings asked for with another domain shows the owner's own
GET_THEIRS = LISTS | TO_SETTINGS | SETTINGS
# neither a bulk action with nothing ticked nor the end of a preview touches a domain
POST_ANYWHERE = {'admin_communities_bulk', 'admin_home', 'admin_theme_preview_stop'} | TO_SETTINGS
POST_MINE = POST_ANYWHERE | ONE_OBJECT | {'admin_site', 'admin_misc', 'admin_sidebar', 'admin_community_restore',
                                          'admin_domain_theme_copy', 'admin_domain_theme_import'}


class TestEveryAdminPage:
    """The owner asks for every page under /admin, naming objects of their own domain, then of another."""

    SECRETS = ('hidden-address@mail.example', '203.0.113.77')

    @pytest.fixture
    def things(self, env, owner):
        """An id for each kind of URL parameter, on the owner's domain and on the other."""
        def on(domain):
            member = env.person(f'user{domain.id}')
            member.site_domain_id, member.email, member.ip_address = domain.id, self.SECRETS[0], self.SECRETS[1]
            community = make_community(f'comm{domain.id}')
            community.site_domain_id = domain.id
            db.session.commit()
            return {'user_id': member.id, 'community_id': community.id, 'domain_id': domain.id}
        return on(env.club), on(env.other)

    @staticmethod
    def any_value(converter):
        if isinstance(converter, AnyConverter):
            return sorted(converter.items)[0]
        return 1 if isinstance(converter, IntegerConverter) else 'x'

    def answers(self, env, owner, browser, ids, method, query=''):
        """What the owner gets from each admin endpoint that answers `method`."""
        client, found = browser(owner), {}
        adapter = env.app.url_map.bind('localhost')
        for rule in env.app.url_map.iter_rules():
            if not rule.endpoint.startswith('admin.') or method.upper() not in rule.methods:
                continue
            values = {name: ids.get(name) or self.any_value(rule._converters[name]) for name in rule.arguments}
            with patch.dict(env.app.config, WTF_CSRF_ENABLED=True):   # some forms name their token
                found[rule.endpoint] = getattr(client, method)(adapter.build(rule.endpoint, values, method.upper()) + query)
        return found

    def open_ones(self, answers):
        """The endpoints that did not refuse, once each has kept the secrets and has not failed."""
        for name, answer in answers.items():
            assert answer.status_code < 500, name
            for secret in self.SECRETS:
                assert secret not in answer.get_data(as_text=True), name
        return {name for name, answer in answers.items() if answer.status_code not in (401, 403, 404)
                and 'permission_denied' not in answer.headers.get('Location', '')}

    @pytest.mark.parametrize('method, whose, allowed', [
        ('get', 0, GET_MINE), ('get', 1, GET_THEIRS), ('post', 0, POST_MINE), ('post', 1, POST_ANYWHERE)])
    def test_the_owner_opens_these_and_no_other(self, env, owner, browser, things, method, whose, allowed):
        ids = things[whose]
        answers = self.answers(env, owner, browser, ids, method, f"?domain={ids['domain_id']}")
        assert {name.removeprefix('admin.') for name in self.open_ones(answers)} == allowed
        for name in self.open_ones(answers):
            page = answers[name].get_data(as_text=True)
            for theirs in ('other.example', f'comm{env.other.id}', f'user{env.other.id}'):
                assert theirs not in page, name

    def test_a_bulk_action_leaves_out_what_is_not_theirs(self, env, owner, browser, things):
        ids = [thing['community_id'] for thing in things]
        browser(owner).post('/admin/communities/bulk', action='delete', ids=ids, confirmed='1', reason='Spam')
        assert [row.community_id for row in CommunityDeletion.query] == [ids[0]]


HOSTILE = '<script>alert(1)</script><img src=x onerror=alert(2)><a href="javascript:alert(3)">x</a><iframe src="//e"></iframe>'


@UIS
def test_an_owner_cannot_run_a_script_through_branding(env, owner, browser, ui):
    """The look of a domain is text and CSS: whatever is put in it, a visitor's page runs none of it."""
    use(ui)
    answer = browser(owner).post(f'/admin/site?domain={env.club.id}', name='Club' + HOSTILE, description='Club' + HOSTILE,
                                 about=HOSTILE, sidebar=HOSTILE, legal_information=HOSTILE, announcement=HOSTILE,
                                 tos_url='javascript:alert(3)', contact_email='owner@club.example',
                                 additional_css=f'a{{}}</style>{HOSTILE}', submit='Save')
    assert answer.status_code == 302
    visitor = env.app.test_client()
    seen = ''
    for path in ('/', '/about'):
        forget_login()
        page = visitor.get(path, base_url=f'https://{SITE}')
        assert page.status_code == 200, path
        soup = BeautifulSoup(page.get_data(as_text=True), 'html.parser')
        assert not [tag for tag in soup.find_all('script') if 'alert(' in tag.get_text() and
                    tag.get('type') != 'application/ld+json'], path
        assert not [tag for tag in soup.find_all(True) if 'onerror' in tag.attrs or
                    tag.name == 'a' and tag.get('href', '').startswith('javascript:') or tag.get('src') == '//e'], path
        seen += page.get_data(as_text=True)
    assert 'Club' in seen and 'alert(1)' in seen   # it was stored
