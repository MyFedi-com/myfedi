"""RBAC build step 8: what a holder scoped to one domain sees and may do in /admin (spec 2026-11-03-rbac-design.md,
What scoped holders see; RB4, RB6, RB8).

Domains X and Y each home a user, a community, a post in it, a report on each and a registration. A holder of each
permission on X sees X's rows only, whatever the list, may act on X's objects and not Y's, and is offered no picker
with one domain. An instance-wide holder sees both, and the picker narrows to one.
"""
import re
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_STATE_NEW
from app.models import Report, Role, RolePermission, SiteDomain, UserRegistration, role_grant
from app.tables.payments import MemberSubscription, Offer, Referral
from app.roles import seed_default_roles
from app.storefront import clear_domain_cache, primary_domain, domain_by_id
from tests.factories import admin_role, grant_role, limit_role, make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


@pytest.fixture
def world(app, db_session):
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    x = SiteDomain(domain='x.scoped.example', scheme='https', federates=True)
    y = SiteDomain(domain='y.scoped.example', scheme='https', federates=True)
    db.session.add_all([x, y])
    db.session.commit()
    clear_domain_cache()

    def homed(tag, domain):
        user = make_user(local, f'{tag}user', local=True)
        user.site_domain_id = domain.id
        community = make_community(f'{tag}comm')
        community.site_domain_id = domain.id
        db.session.commit()
        post = make_post(community, user, f'https://test.piefed.local/post/{tag}', title=f'{tag} post title')
        post.down_votes, post.score = 5, -5   # on the content page's "trash" list
        db.session.add_all([
            Report(reasons=f'{tag} user report', type=0, reporter_id=founder.id, suspect_user_id=user.id,
                   status=REPORT_STATE_NEW, source_instance_id=1),
            Report(reasons=f'{tag} post report', type=1, reporter_id=founder.id, suspect_post_id=post.id,
                   suspect_user_id=user.id, in_community_id=community.id, status=REPORT_STATE_NEW,
                   source_instance_id=1),
            UserRegistration(user_id=user.id, answer=f'{tag} answer', status=0),
            Referral(referrer_id=founder.id, referred_id=user.id, code=f'{tag}code'),
        ])
        db.session.commit()
        return user, community, post

    on_x = homed('xx', x)
    on_y = homed('yy', y)
    client = app.test_client()
    yield type('World', (), dict(app=app, client=client, x=x, y=y, local=local, founder=founder,
                                 on_x=on_x, on_y=on_y))
    clear_domain_cache()


def holder(world, name, *permissions, domain=None):
    """A holder of `permissions` on `domain` (instance-wide for None), signed in."""
    user = make_user(world.local, name, local=True)
    user.verified = True
    role = Role(name=f'role-{name}')
    db.session.add(role)
    db.session.commit()
    for permission in permissions:
        db.session.add(RolePermission(role_id=role.id, permission=permission))
    db.session.commit()
    if domain:
        limit_role(role, domain)
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    login(world.client, user)
    return user


def body(world, path):
    """The page, without the picker: its options name every domain the holder may pick."""
    response = world.client.get(path)
    assert response.status_code == 200, (path, response.status_code, response.headers.get('Location'))
    page = response.get_data(as_text=True)
    picker = re.search(r'<form method="get"[^>]*id="domain-picker"[^>]*>.*?</form>', page, re.S)
    return page.replace(picker.group(0), '<form id="domain-picker"></form>') if picker else page


def csrf(world):
    """Fact 355: `login_required(csrf=True)` checks the token itself. Made once a test: a second `generate_csrf`
    answers from `g` and puts nothing in the session."""
    if getattr(world, 'token', None):
        return world.token
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf
    from flask import g
    with world.app.test_request_context():
        g.pop('csrf_token', None)   # a page rendered earlier in the test left one there, unsaved in this session
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with world.client.session_transaction() as session:
        session['csrf_token'] = raw
    world.token = token
    return token


def post(world, path, **kwargs):
    return world.client.post(path, data={'csrf_token': csrf(world), **kwargs.pop('data', {})}, **kwargs)


LISTS = [
    ('administer all users', '/admin/users?local_remote=local', 'xxuser', 'yyuser'),
    ('administer all users', '/admin/reports', 'xx user report', 'yy user report'),
    ('administer all users', '/admin/reports', 'xx post report', 'yy post report'),
    ('administer all users', '/admin/referrals', 'xxuser', 'yyuser'),
    ('administer communities pages', '/admin/communities', 'xxcomm', 'yycomm'),
    ('administer communities pages', '/admin/content?show=trash&days=0', 'xx post title', 'yy post title'),
    ('approve registrations', '/admin/approve_registrations', 'xx answer', 'yy answer'),
    ('edit domain branding', '/admin/domains', 'x.scoped.example', 'y.scoped.example'),
]


@pytest.mark.parametrize('permission,path,mine,theirs', LISTS, ids=[f'{p}:{path}:{m}' for p, path, m, _ in LISTS])
def test_a_holder_on_x_sees_only_xs_rows(world, permission, path, mine, theirs):
    holder(world, 'xholder', permission, domain=world.x)
    page = body(world, path)
    assert mine in page and theirs not in page


@pytest.mark.parametrize('permission,path,mine,theirs', LISTS, ids=[f'{p}:{path}:{m}' for p, path, m, _ in LISTS])
def test_an_instance_wide_holder_sees_both_and_the_picker_narrows(world, permission, path, mine, theirs):
    holder(world, 'wideholder', permission)
    page = body(world, path)
    assert mine in page and theirs in page
    assert 'id="domain-picker"' in page
    narrowed = body(world, f'{path}{"&" if "?" in path else "?"}domain={world.x.id}')
    assert mine in narrowed and theirs not in narrowed
    again = body(world, path)   # the pick is kept, so the next page is narrowed too
    assert theirs not in again
    assert theirs in body(world, f'{path}{"&" if "?" in path else "?"}domain=0')


@pytest.mark.parametrize('wide', [False, True])
def test_only_an_instance_wide_holder_sees_paying_referrals(world, wide):
    """A referrer's paying count spans every domain, so a holder on one domain is not shown it (organizer reward,
    spec 2026-12-17 D2)."""
    holder(world, 'holder2', 'administer all users', domain=None if wide else world.x)
    page = body(world, '/admin/referrals')
    assert ('Paying referrals' in page) is wide and ('Free until' in page) is wide


def test_a_holder_on_one_domain_is_told_which_and_cannot_pick_another(world):
    holder(world, 'xholder', 'administer all users', domain=world.x)
    page = body(world, f'/admin/users?local_remote=local&domain={world.y.id}')
    assert 'Domain: x.scoped.example' in page and 'yyuser' not in page


def test_a_holder_on_both_domains_picks_between_them(world):
    user = holder(world, 'bothholder', 'administer all users', domain=world.x)
    limit_role(Role.query.filter_by(name='role-bothholder').one(), world.x, world.y)
    assert user
    page = body(world, '/admin/users?local_remote=local')
    assert 'xxuser' in page and 'yyuser' in page
    assert 'All of mine' in world.client.get('/admin/users').get_data(as_text=True)


def test_nobody_without_the_permission_anywhere_opens_a_list(world):
    holder(world, 'nobody', 'view modlog', domain=world.x)
    for _, path, _, _ in LISTS:
        response = world.client.get(path)
        assert response.status_code == 302 and 'permission_denied' in response.headers['Location'], path


def test_the_domains_page_hides_adding_and_deleting_from_a_branding_holder(world):
    holder(world, 'brander', 'edit domain branding', domain=world.x)
    page = body(world, '/admin/domains')
    assert 'Add a domain' not in page and 'admin/domains/' + str(world.x.id) + '/delete' not in page
    assert f'/admin/site?domain={world.x.id}' in page
    response = post(world, '/admin/domains', data={'domain': 'new.example', 'scheme': 'https'})
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert SiteDomain.query.filter_by(domain='new.example').first() is None


def test_an_admin_still_sees_every_domain_and_the_add_form(world):
    admin = make_user(world.local, 'boss', local=True)
    grant_role(admin, admin_role())
    login(world.client, admin)
    page = body(world, '/admin/domains')
    assert 'Add a domain' in page and 'y.scoped.example' in page


# --------------------------------------------------------------------------
# Acting on one object
# --------------------------------------------------------------------------

def test_a_holder_on_x_edits_xs_community_and_not_ys(world):
    holder(world, 'xcomms', 'administer communities pages', domain=world.x)
    with patch('app.admin.routes.render_template', return_value='rendered'):   # its template needs a real CSRF field
        assert world.client.get(f'/admin/community/{world.on_x[1].id}/edit').status_code == 200
    response = world.client.get(f'/admin/community/{world.on_y[1].id}/edit')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    response = post(world, f'/admin/community/{world.on_y[1].id}/delete')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert world.on_y[1].banned is not True


def test_a_holder_on_x_edits_xs_users_but_not_ys_nor_one_who_holds_a_grant(world):
    """RB4 and RB6."""
    me = holder(world, 'xusers', 'administer all users', domain=world.x)
    assert world.client.get(f'/admin/user/{world.on_x[0].id}/edit').status_code == 200
    for target in (world.on_y[0], me):
        response = world.client.get(f'/admin/user/{target.id}/edit')
        assert response.status_code == 302 and 'permission_denied' in response.headers['Location'], target.user_name
    response = post(world, f'/admin/user/{world.on_y[0].id}/delete')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert world.on_y[0].banned is not True


def test_an_instance_wide_holder_who_is_not_admin_cannot_edit_or_delete_an_admin(world):
    """D1178, through may_act_on_user: the edit form can ban, so it is refused as a ban would be."""
    holder(world, 'wideusers', 'administer all users')
    admin = make_user(world.local, 'boss', local=True)
    grant_role(admin, admin_role())
    response = world.client.get(f'/admin/user/{admin.id}/edit')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    response = post(world, f'/admin/user/{admin.id}/delete')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert world.client.get(f'/admin/user/{world.on_y[0].id}/edit').status_code == 200


def test_a_holder_on_x_approves_xs_registrations_and_not_ys(world):
    holder(world, 'xapprover', 'approve registrations', domain=world.x)
    post(world, f'/admin/approve_registrations/{world.on_x[0].id}/approve')
    assert UserRegistration.query.filter_by(user_id=world.on_x[0].id).one().status == 1
    for action in ('approve', 'deny'):
        response = post(world, f'/admin/approve_registrations/{world.on_y[0].id}/{action}')
        assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert UserRegistration.query.filter_by(user_id=world.on_y[0].id).one().status == 0


def test_a_holder_on_x_may_resend_xs_verification_email_only(world):
    holder(world, 'xmailer', 'administer all users', domain=world.x)
    response = post(world, f'/admin/user/{world.on_y[0].id}/resend_email', headers={'HX-Request': 'true'})
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']


# --------------------------------------------------------------------------
# The modlog (RB9) and the API's lists
# --------------------------------------------------------------------------

def modlog_entries(world):
    from app.models import ModLog
    entries = {}
    for tag, (user, community, _) in (('xx', world.on_x), ('yy', world.on_y)):
        for public in (True, False):
            name = f'{tag}-{"public" if public else "private"}-reason'
            entry = ModLog(user_id=world.founder.id, type='admin', action='ban_user', target_user_id=user.id,
                           reason=name, link=f'u/{tag}{public}', link_text=f'{tag}{public}', public=public)
            db.session.add(entry)
            entries[name] = entry
    db.session.commit()
    return entries


def test_a_holder_on_x_sees_xs_whole_modlog_and_the_public_rest(world):
    modlog_entries(world)
    holder(world, 'xmodlog', 'view modlog', 'administer all communities', domain=world.x)
    page = world.client.get('/modlog').get_data(as_text=True)
    assert 'xxFalse' in page and 'xxTrue' in page and 'yyTrue' in page and 'yyFalse' not in page
    assert 'xx-private-reason' in page and 'yy-public-reason' not in page   # reasons for their own domain only


def test_an_instance_wide_holder_filters_the_modlog_by_domain(world):
    modlog_entries(world)
    holder(world, 'widemodlog', 'view modlog')
    page = world.client.get('/modlog').get_data(as_text=True)
    assert 'xxFalse' in page and 'yyFalse' in page and 'id="modlog-domain"' in page
    narrowed = world.client.get(f'/modlog?domain={world.x.id}').get_data(as_text=True)
    assert 'xxFalse' in narrowed and 'yyFalse' not in narrowed and 'yyTrue' not in narrowed


def test_a_grant_logged_on_a_domain_is_that_domains_entry(world):
    """An entry that records a domain (ModLog.site_domain_id) is in that domain's log."""
    from app.visibility import modlog_domain_clause
    from app.models import ModLog
    entry = ModLog(user_id=world.founder.id, type='admin', action='grant_role', site_domain_id=world.x.id,
                   link_text='a grant', public=False)
    db.session.add(entry)
    db.session.commit()
    assert ModLog.query.filter(modlog_domain_clause(frozenset({world.x.id}))).all() == [entry]
    assert ModLog.query.filter(modlog_domain_clause(frozenset({world.y.id}))).count() == 0


def bearer(user):
    return f'Bearer {user.encode_jwt_token()}'


def test_the_apis_modlog_shows_a_holder_on_x_xs_private_entries_only(world):
    from flask import g
    from app.api.alpha.utils.misc import get_modlog
    from app.models import Site
    modlog_entries(world)
    user = holder(world, 'apimodlog', 'view modlog', domain=world.x)
    g.site = db.session.get(Site, 1)
    reasons = {entry['mod_ban']['reason'] for entry in get_modlog(bearer(user), {'type_': 'ModBan', 'limit': 50})['banned']}
    assert reasons == {'xx-public-reason', 'xx-private-reason', 'yy-public-reason'}


def test_the_apis_report_lists_name_a_holder_on_xs_reports_only(world):
    from flask import g
    from app.api.alpha.utils.post import get_post_report_list
    from app.models import Site
    user = holder(world, 'apireports', 'moderate all communities', domain=world.x)
    g.site, g.admin_ids = db.session.get(Site, 1), []
    reasons = {r['post_report']['reason'] for r in get_post_report_list(bearer(user), {})['post_reports']}
    assert reasons == {'xx post report'}


def test_the_apis_registrations_are_a_holder_on_xs_only(world):
    from flask import g
    from app.api.alpha.utils.admin import get_registration_list, put_registration_approve
    from app.models import Site
    user = holder(world, 'apiapprover', 'approve registrations', domain=world.x)
    g.site, g.admin_ids = db.session.get(Site, 1), []
    answers = {r['answer'] for r in get_registration_list(bearer(user), {})['registrations']}
    assert answers == {'xx answer'}
    with pytest.raises(Exception, match='Insufficient permissions'):
        put_registration_approve(bearer(user), {'user_id': world.on_y[0].id, 'approve': True})
    assert UserRegistration.query.filter_by(user_id=world.on_y[0].id).one().status == 0


def test_a_local_only_domain_is_offered_by_the_picker_on_its_own_storefront_alone(app, db_session):
    """Follow-up F6: it is never named off its own domain, and an admin there still needs to pick it."""
    from app.admin.scope import domain_choices
    make_instance('test.piefed.local', software='piefed')
    closed = SiteDomain(domain='closed.scoped.example', scheme='https', federates=False)
    db.session.add(closed)
    db.session.commit()
    clear_domain_cache()
    try:
        with patch('app.admin.scope.current_storefront', return_value=domain_by_id(closed.id)):
            assert (closed.id, closed.domain) in domain_choices(None)
        with patch('app.admin.scope.current_storefront', return_value=primary_domain()):
            assert (closed.id, closed.domain) not in domain_choices(None)
    finally:
        clear_domain_cache()


# --------------------------------------------------------------------------
# RB13: creating accounts on a domain
# --------------------------------------------------------------------------

@pytest.fixture
def modes(app, db_session):
    """Domains in each mode, and what the add-user form needs. The primary domain's own mode is the site's."""
    local = make_instance('test.piefed.local', software='piefed')
    founder = make_user(local, 'founder', local=True)
    assert founder.id == 1
    rows = {mode: SiteDomain(domain=f'{mode}.modes.example', scheme='https', federates=True,
                             registration_mode={'anyone': None, 'closed': 'Closed'}[mode])
            for mode in ('anyone', 'closed')}
    db.session.add_all(rows.values())
    db.session.commit()
    clear_domain_cache()
    yield type('Modes', (), dict(app=app, client=app.test_client(), local=local, founder=founder, rows=rows))
    clear_domain_cache()


def add_user(world, domain, name='newbie'):
    data = {'user_name': name, 'email': f'{name}@example.com', 'password': 'password123',
            'password2': 'password123', 'ignore_bots': '0', 'hide_nsfw': '1', 'hide_nsfl': '1', 'grant_scope': '0',
            'site_domain': str(domain.id), 'submit': 'Save', 'csrf_token': csrf(world)}
    with patch('app.admin.routes.finalize_user_setup'):
        return world.client.post('/admin/users/add', data=data, content_type='multipart/form-data')


def grant_on(world, name, *domains):
    """A holder of `administer all users` on each of `domains`, signed in."""
    user = holder(world, name, 'administer all users', domain=domains[0])
    limit_role(Role.query.filter_by(name=f'role-{name}').one(), *domains)
    return user


@pytest.mark.parametrize('mode', ['closed', 'anyone'])
def test_a_holder_on_a_domain_creates_its_accounts_whatever_its_registration_setting(modes, mode):
    """Owner ruling 2026-11-05: the permission decides. The setting only says whether the public may sign up."""
    from app.models import User
    grant_on(modes, 'scoped', modes.rows[mode])
    add_user(modes, modes.rows[mode])
    assert User.query.filter_by(user_name='newbie').one().site_domain_id == modes.rows[mode].id


def test_a_holder_on_one_domain_cannot_create_an_account_on_another(modes):
    from app.models import User
    grant_on(modes, 'scoped', modes.rows['closed'])
    add_user(modes, modes.rows['anyone'])
    assert User.query.filter_by(user_name='newbie').first() is None


def test_the_form_offers_a_scoped_holder_only_the_domains_they_hold_it_on(modes):
    grant_on(modes, 'scoped', modes.rows['closed'])
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        modes.client.get('/admin/users/add')
    assert [c.label for c in render.call_args.kwargs['form'].site_domain.choices] == ['closed.modes.example']


def test_a_holder_who_may_create_is_offered_the_button(modes):
    grant_on(modes, 'scoped', modes.rows['closed'])
    assert 'Add local user' in body(modes, '/admin/users?local_remote=local')


@pytest.mark.parametrize('mode', ['anyone', 'closed'])
def test_an_instance_wide_holder_creates_accounts_on_any_domain(modes, mode):
    from app.models import User
    holder(modes, 'wide', 'administer all users')
    add_user(modes, modes.rows[mode])
    assert User.query.filter_by(user_name='newbie').first() is not None


def test_a_holder_on_a_domain_this_worker_does_not_list_yet_is_refused_the_form(modes, monkeypatch):
    """Audit L3: the decorator reads the grants (they reach some domain), the route the cached domain_rows() (memoized
    for 300 s, shared between workers). A holder scoped only to a domain the cache does not list yet holds it on no
    creatable domain: refused, not offered a form with no domain to choose. The tests run on NullCache, so the stale
    cache is the rows read before the domain was added."""
    import app.admin.scope as admin_scope
    from app.models import User
    from app.storefront import domain_rows
    with modes.app.app_context():
        cached = domain_rows()
    monkeypatch.setattr(admin_scope, 'domain_rows', lambda: cached)
    newer = SiteDomain(domain='newer.modes.example', scheme='https', federates=True)
    db.session.add(newer)
    db.session.commit()   # added by another worker: this one's cache does not list it yet
    grant_on(modes, 'scoped', newer)

    response = modes.client.get('/admin/users/add')

    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    add_user(modes, newer)
    assert User.query.filter_by(user_name='newbie').first() is None


def test_nobody_without_the_permission_opens_the_form(modes):
    holder(modes, 'other', 'ban users', domain=modes.rows['closed'])
    response = modes.client.get('/admin/users/add')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']


# --------------------------------------------------------------------------
# The seeded Staff role as the owner ruled it (2026-11-05)
# --------------------------------------------------------------------------

@pytest.fixture
def seeded(app, db_session):
    local = make_instance('test.piefed.local', software='piefed')
    peer = make_instance('peer.example', software='piefed')
    make_user(local, 'founder', local=True)
    first = SiteDomain(domain='first.scoped.example', scheme='https', federates=True, is_primary=True)
    other = SiteDomain(domain='other.scoped.example', scheme='https', federates=True)
    db.session.add_all([first, other])
    db.session.commit()
    clear_domain_cache()
    staff = seed_default_roles()['Staff']
    db.session.commit()
    holder_ = make_user(local, 'staffer', local=True)
    grant_role(holder_, staff)
    yield type('Seeded', (), dict(local=local, peer=peer, first=first, other=other, holder=holder_))
    clear_domain_cache()


def test_seeded_staff_administers_and_moderates_the_default_domain_and_no_other(seeded):
    from app.permissions import user_access
    uid = seeded.holder.id
    unstamped, elsewhere = make_user(seeded.local, 'unstamped', local=True), make_user(seeded.local, 'elsewhere', local=True)
    elsewhere.site_domain_id = seeded.other.id
    db.session.commit()
    for permission in ('administer all users', 'ban users', 'moderate all communities'):
        assert user_access(permission, uid, on=unstamped) is True, permission
        assert user_access(permission, uid, on=seeded.first) is True, permission
        assert user_access(permission, uid, on=elsewhere) is False, permission


def test_seeded_staff_reaches_no_remote_row_and_keeps_its_instance_only_permissions(seeded):
    """A consequence of the ruling that the owner's upgrade note names: a remote row belongs to no domain (RB4)."""
    from app.permissions import may_ban, user_access
    uid = seeded.holder.id
    remote = make_user(seeded.peer, 'remy')
    far = make_community('far', host='peer.example')
    far.ap_id, far.instance_id = 'far@peer.example', seeded.peer.id
    db.session.commit()
    assert user_access('moderate all communities', uid, on=far) is False
    assert may_ban(seeded.holder, remote) is False
    assert user_access('manage topics', uid) is True


def test_user_administration_does_not_open_other_peoples_conversations(seeded):
    """Found on a copy of production: a role with `administer all users` must not gain `read private messages` on the way
    up. On the web they were an admin's alone."""
    from app.permissions import STAFF_PERMISSIONS, user_access
    assert 'read private messages' not in STAFF_PERMISSIONS
    assert user_access('read private messages', seeded.holder.id) is False


# --------------------------------------------------------------------------
# /admin/users offers only what would be allowed: each link's route refuses the rest
# --------------------------------------------------------------------------

def _a_role(name):
    role = Role(name=name)
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission='view modlog'))   # a role with none is no privilege
    db.session.commit()
    return role


def user_links(world, user):
    """Which of a row's links /admin/users offers for `user`."""
    page = world.client.get('/admin/users?local_remote=local').get_data(as_text=True)
    return {'edit': f'/admin/user/{user.id}/edit' in page, 'delete': f'/admin/user/{user.id}/delete' in page,
            'ban': f'/u/{user.link()}/ban' in page, 'media': f'/admin/media?user_id={user.id}' in page}


def test_a_limited_holder_is_offered_what_they_may_do_to_a_plain_account(world):
    holder(world, 'plainholder', 'administer all users', 'ban users', domain=world.x)

    assert user_links(world, world.on_x[0]) == {'edit': True, 'delete': True, 'ban': True, 'media': False}


def test_a_limited_holder_is_offered_nothing_for_someone_with_a_role(world):
    """RB6: a role holder on the holder's own domain is listed, and every one of these would be refused."""
    target = world.on_x[0]
    grant_role(target, Role.query.filter_by(name='role-otherrole').first() or _a_role('role-otherrole'))
    holder(world, 'rowholder', 'administer all users', 'ban users', domain=world.x)

    assert user_links(world, target) == {'edit': False, 'delete': False, 'ban': False, 'media': False}


def test_holding_only_administer_all_users_offers_no_ban(world):
    holder(world, 'noban', 'administer all users', domain=world.x)

    links = user_links(world, world.on_x[0])

    assert links['edit'] and links['delete'] and not links['ban']


@pytest.mark.parametrize('permissions, offered', [(('administer all users',), False),
                                                   (('administer all users', 'ban users'), True)],
                         ids=['without ban users', 'with ban users'])
def test_an_unban_is_offered_only_to_who_may_ban(world, permissions, offered):
    target = world.on_x[0]
    target.banned = True
    db.session.commit()
    holder(world, 'unbanholder', *permissions, domain=world.x)

    page = world.client.get('/admin/users?local_remote=local').get_data(as_text=True)

    assert (f'/u/{target.link()}/unban' in page) is offered


def test_media_is_offered_to_who_holds_manage_media(world):
    holder(world, 'mediaholder', 'administer all users', 'manage media')

    assert user_links(world, world.on_x[0])['media'] is True


def test_an_admin_is_offered_everything_but_a_ban_on_the_founder(world):
    admin = make_user(world.local, 'theadmin', local=True)
    admin.verified = True
    grant_role(admin, admin_role())
    login(world.client, admin)

    assert user_links(world, world.on_x[0]) == {'edit': True, 'delete': True, 'ban': True, 'media': True}
    assert user_links(world, world.founder)['ban'] is False   # D583: nobody bans user 1


# --------------------------------------------------------------------------
# Who pays is monetization's business (2026-11-15)
# --------------------------------------------------------------------------


def subscribed(world):
    """X's user holds a subscription and Y's held one that lapsed."""
    offer = Offer(provider_kind='btcpay', kind='subscription', title='Furcas', offer_group='tiers', amount_minor=666,
                  currency='usd', interval='month')
    db.session.add(offer)
    db.session.commit()
    db.session.add_all([
        MemberSubscription(user_id=world.on_x[0].id, offer_id=offer.id, provider_kind='btcpay', provider_reference='rx',
                           status='active'),
        MemberSubscription(user_id=world.on_y[0].id, offer_id=offer.id, provider_kind='btcpay', provider_reference='ry',
                           status='ended')])
    db.session.commit()


def with_money_on(world, user, domain):
    role = Role(name=f'money-{user.user_name}')
    db.session.add(role)
    db.session.commit()
    db.session.add(RolePermission(role_id=role.id, permission='manage monetization'))
    db.session.commit()
    if domain:
        limit_role(role, domain)
    grant_role(user, role)


def test_a_user_administrator_without_monetization_sees_no_subscriptions(world):
    subscribed(world)
    holder(world, 'usersonly', 'administer all users')
    page = body(world, '/admin/users')
    assert 'Furcas' not in page and 'name="subscription"' not in page
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        world.client.get('/admin/users?subscription=never')
    assert render.call_args.kwargs['subscription'] == '' and render.call_args.kwargs['subscriptions'] == {}
    assert render.call_args.kwargs['users'].total == 4   # founder, X's, Y's, the holder: nothing filtered


def test_monetization_on_one_domain_is_no_monetization(world):
    """'manage monetization' is instance-wide only (not scopable): a grant on X carries none of it, so X's payments
    are no more shown than Y's."""
    subscribed(world)
    user = holder(world, 'moneyonx', 'administer all users')
    with_money_on(world, user, world.x)
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        world.client.get('/admin/users?subscription=lapsed')
    assert render.call_args.kwargs['subscriptions'] == {} and render.call_args.kwargs['subscription'] == ''


def test_an_instance_wide_monetization_holder_sees_everyones(world):
    subscribed(world)
    user = holder(world, 'moneyall', 'administer all users')
    with_money_on(world, user, None)
    page = body(world, '/admin/users')
    assert 'name="subscription"' in page
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        world.client.get('/admin/users')
    assert set(render.call_args.kwargs['subscriptions']) == {world.on_x[0].id, world.on_y[0].id}


@pytest.mark.parametrize('action', ['resolve', 'ignore'])
def test_a_holder_on_x_acts_on_xs_reports_and_not_ys(world, action):
    """The admin queue's Resolve and Ignore find the report within the caller's scope, as the queue lists it: a
    report about Y's account or Y's post is a 404 to a holder scoped to X, and stays open."""
    holder(world, f'reporter{action}', 'administer all users', domain=world.x)
    reports = {r.reasons: r.id for r in Report.query.all()}

    for reason in ('yy user report', 'yy post report'):
        assert post(world, f'/admin/report/{reports[reason]}/{action}').status_code == 404
    for reason in ('xx user report', 'xx post report'):
        assert post(world, f'/admin/report/{reports[reason]}/{action}').status_code == 302

    db.session.expire_all()
    status = {r.reasons: r.status for r in Report.query.all()}
    assert status['yy user report'] == status['yy post report'] == REPORT_STATE_NEW
    assert status['xx user report'] != REPORT_STATE_NEW and status['xx post report'] != REPORT_STATE_NEW
