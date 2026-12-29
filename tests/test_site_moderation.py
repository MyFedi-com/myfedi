"""What somebody who runs one domain may do about its accounts: silence them and report them to the site's admins
(app/shared/site_moderation.py, app/user/site_moderation_routes.py), and whom that reaches. A role that came with a
subscription protects nobody from a holder on one domain; a role an admin gave does (`may_act_on_user`).
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.constants import NOTIF_MODERATION, NOTIF_REPORT, POST_STATUS_REVIEWING, REPORT_STATE_DISCARDED, \
    REPORT_STATE_ESCALATED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED, REPORT_TYPE_USER
from app.models import AccountWarning, ModLog, Notification, Post, Report, RoleGrant, SiteDomain, User, \
    default_config, utcnow
from app.permissions import BY_NAME, STAFF_PERMISSIONS, ban_refusal, holds_any_grant, holds_given_grant, \
    may_act_on_content, may_act_on_user, may_ban, may_reset_password, unban_refusal
from app.shared import account_state, site_moderation
from app.shared.admin import may_administer
from app.shared.report import admin_refusal, delete_report, ignore_report, moderator_refusal, reopen_report, \
    resolve_report
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import grant_role, make_post, make_post_reply, make_user
from tests.test_admin_site_profile import csrf, login
from tests.test_permissions_scope import role_with, scoped_holder, world  # noqa: F401 (world is a fixture)

pytestmark = pytest.mark.usefixtures('site')

OWNER = ('silence users', 'moderate all communities')
UIS = pytest.mark.parametrize('ui', ['classic', 'modern'])


def pays(person, *permissions, expires_at=None):
    """`person` holds a role with these permissions through a subscription."""
    role = role_with(f'tier-{person.user_name}', *(permissions or ('exempt from upload limits',)))
    db.session.add(RoleGrant(user_id=person.id, role_id=role.id, via_tier=True, expires_at=expires_at))
    db.session.commit()


@pytest.fixture
def site_x(app, world):  # noqa: F811
    """A federating domain, as the world's X, with its owner, an admin of the whole site who is not user 1, a paying member, a member of
    staff and an ordinary member, each homed there; `client(user)` is a signed-in browser on
    the primary domain, which hides the accounts of a domain that does not federate."""
    world.x = SiteDomain(domain='owned.parity.example', scheme='https', federates=True)
    db.session.add(world.x)
    db.session.commit()
    world.community_x.site_domain_id = world.x.id
    db.session.commit()
    clear_domain_cache()

    def homed(person):
        person.site_domain_id = world.x.id
        person.verified = True
        db.session.commit()
        return person

    owner = homed(scoped_holder(world, 'xowner', world.x, *OWNER))
    admin = make_user(world.local, 'siteadmin', local=True)
    admin.verified = True
    grant_role(admin, role_with('User admins', 'administer all users'))
    payer = homed(make_user(world.local, 'payer', local=True))
    pays(payer)
    staffer = homed(scoped_holder(world, 'xstaff', world.x, 'approve registrations'))
    member = homed(world.on_x)

    def client(user):
        g.pop('csrf_token', None)   # a second browser of the test would get the first one's token
        browser = app.test_client()
        login(browser, user)
        token = csrf(app, browser)

        def get(path):
            forget_login()
            return browser.get(path)

        def post(path, **data):
            forget_login()
            return browser.post(path, data={'csrf_token': token, **data})

        return SimpleNamespace(get=get, post=post)

    return SimpleNamespace(world=world, owner=owner, admin=admin, payer=payer, staffer=staffer, member=member,
                           client=client)


def use(ui):
    default_config().default_ui = ui
    db.session.commit()


def fresh(person):
    db.session.expire_all()
    return db.session.get(User, person.id)


def path(person, page, query=''):
    return f'/u/{person.link()}/{page}{query}'


def page_of(client, person):
    return client.get(f'/u/{person.link()}').get_data(as_text=True)


# --- whom a holder on one domain reaches ---

def test_only_a_role_an_admin_gave_is_a_given_one(site_x):
    assert holds_given_grant(1) and holds_given_grant(site_x.staffer.id)
    assert holds_any_grant(site_x.payer.id) and not holds_given_grant(site_x.payer.id)
    assert not holds_given_grant(site_x.member.id)


def test_a_payer_an_admin_also_gave_a_role_is_staff(site_x):
    grant_role(site_x.payer, role_with('Helpers', 'approve registrations'))
    assert not may_act_on_user(site_x.owner, site_x.payer, 'silence users')


@UIS
def test_a_domain_admin_resets_no_password_of_a_role_holder(site_x, ui):
    """The link signs its holder in as the account, with every role it has, one that came with a subscription too."""
    use(ui)
    domain_admin = scoped_holder(site_x.world, 'xadmin', site_x.world.x, 'administer all users')
    domain_admin.site_domain_id, domain_admin.verified = site_x.world.x.id, True
    db.session.commit()
    assert may_act_on_user(domain_admin, site_x.payer, 'administer all users')
    assert not may_reset_password(domain_admin, site_x.staffer)
    client = site_x.client(domain_admin)
    for person, allowed in ((site_x.payer, False), (site_x.member, True)):
        edit, reset = (f'/admin/user/{person.id}/{page}' for page in ('edit', 'reset_password'))
        assert (reset in client.get(edit).get_data(as_text=True)) is allowed
        assert ('permission_denied' in client.post(reset).headers['Location']) is not allowed


def test_an_admin_of_every_domain_resets_a_payers_password(site_x):
    assert may_reset_password(site_x.admin, site_x.payer)


def _report_about(person):
    report = Report(type=REPORT_TYPE_USER, suspect_user_id=person.id, reasons='r', status=REPORT_STATE_NEW)
    db.session.add(report)
    db.session.commit()
    return report


# Each caller of may_act_on_user, asked by a holder on X alone: whether it lets them act on the person
CALLERS = {
    'ban': ('ban users', lambda w, a, p: may_ban(a, p)),
    'ban page': ('ban users', lambda w, a, p: ban_refusal(a, p) is None),
    'ban by manage users': ('manage users', lambda w, a, p: ban_refusal(a, p) is None),
    'unban': ('ban users', lambda w, a, p: unban_refusal(a, p) is None),
    'admin APIs': ('administer all users', lambda w, a, p: may_administer(a, p)),
    'admin queue': ('administer all users', lambda w, a, p: admin_refusal(a, _report_about(p)) is None),
    'community queue': ('moderate all communities',
                        lambda w, a, p: moderator_refusal(a, _report_about(p), w.community_x) is None),
    'content': ('remove and restore content', lambda w, a, p: may_act_on_content(
        a, make_post(w.community_x, p, f'https://test.piefed.local/post/{p.id}'), 'remove and restore content')),
    'silence': ('silence users', lambda w, a, p: site_moderation.may_silence(a, p)),
    'silence by administration': ('administer all users', lambda w, a, p: site_moderation.may_silence(a, p)),
}


@pytest.mark.parametrize('caller', CALLERS)
def test_every_caller_reaches_paying_members_and_never_staff(site_x, caller):
    permission, allows = CALLERS[caller]
    actor = scoped_holder(site_x.world, 'xholder', site_x.world.x, permission)
    assert allows(site_x.world, actor, site_x.member)
    assert allows(site_x.world, actor, site_x.payer)
    assert not allows(site_x.world, actor, site_x.staffer)


@pytest.mark.parametrize('page, permission', [('/admin/user/{0}/edit', 'administer all users')])
def test_the_edit_page_opens_for_a_paying_member_and_not_for_staff(site_x, page, permission):
    client = site_x.client(scoped_holder(site_x.world, 'xeditor', site_x.world.x, permission))
    assert client.get(page.format(site_x.payer.id)).status_code == 200
    refused = client.get(page.format(site_x.staffer.id))
    assert refused.status_code == 302 and 'permission_denied' in refused.location


def test_deleting_a_profile_reaches_a_paying_member_and_not_staff(site_x):
    client = site_x.client(scoped_holder(site_x.world, 'xdeleter', site_x.world.x, 'manage users'))
    assert client.post(path(site_x.staffer, 'delete')).status_code == 401
    assert client.post(path(site_x.payer, 'delete')).status_code == 302
    assert fresh(site_x.payer).deleted and not fresh(site_x.staffer).deleted


def test_nobody_silences_themselves_the_first_account_another_domains_or_a_remote_one(site_x):
    may, w = site_moderation.may_silence, site_x.world
    assert not may(site_x.owner, site_x.owner)
    assert not may(site_x.owner, w.on_y)
    assert not may(site_x.owner, w.remote)
    assert not may(site_x.owner, site_x.admin)
    assert not may(site_x.admin, w.founder)
    assert not may(site_x.member, site_x.payer)
    assert may(site_x.admin, w.remote)


def test_the_permission_is_limited_to_a_domain_and_given_to_no_role_by_default():
    assert BY_NAME['silence users'].scopable and 'silence users' not in STAFF_PERMISSIONS


# --- the silence ---

@UIS
def test_an_owner_silences_from_the_profile_and_lifts_it(site_x, ui):
    use(ui)
    client, payer = site_x.client(site_x.owner), site_x.payer
    page = page_of(client, payer)
    assert path(payer, 'silence') in page and path(payer, 'unsilence') not in page
    assert path(payer, 'ban"') not in page and 'reposter' not in page and '/admin/user/' not in page

    form = client.get(path(payer, 'silence')).get_data(as_text=True)
    assert 'Their comments are refused' in form and payer.email not in form

    done = client.post(path(payer, 'silence'), text='Cool off.')
    assert done.status_code == 302 and done.location.endswith(f'/u/{payer.link()}')
    assert account_state.is_silenced(fresh(payer))
    warning = AccountWarning.query.one()
    assert (warning.target_user_id, warning.account_id, warning.action, warning.text) == \
        (payer.id, site_x.owner.id, 'silence', 'Cool off.')
    assert Notification.query.filter_by(user_id=payer.id, subtype='account_warning').count() == 1

    page = page_of(client, payer)
    assert path(payer, 'unsilence') in page and path(payer, 'silence"') not in page
    assert client.post(path(payer, 'unsilence')).status_code == 302
    assert not fresh(payer).ban_posts and not fresh(payer).ban_comments
    assert [entry.action for entry in ModLog.query.order_by(ModLog.id)] == ['silence_user', 'unsilence_user']


def test_a_second_silence_warns_nobody_again(site_x):
    client = site_x.client(site_x.owner)
    client.post(path(site_x.payer, 'silence'))
    client.post(path(site_x.payer, 'silence'), text='Again')
    assert AccountWarning.query.count() == 1


def test_a_silence_an_approved_post_half_lifted_can_still_be_lifted(site_x):
    account_state.set_silenced(site_x.owner, site_x.payer, True)
    site_x.payer.ban_posts = False
    db.session.commit()
    assert path(site_x.payer, 'unsilence') in page_of(site_x.client(site_x.owner), site_x.payer)
    assert site_moderation.lift_silence(site_x.owner, site_x.payer)
    assert not fresh(site_x.payer).ban_comments


def test_a_new_account_waiting_for_its_first_approval_has_no_silence_to_lift(site_x):
    site_x.payer.ban_posts = True
    db.session.commit()
    client = site_x.client(site_x.owner)
    assert path(site_x.payer, 'unsilence') not in page_of(client, site_x.payer)
    client.post(path(site_x.payer, 'unsilence'))
    assert fresh(site_x.payer).ban_posts


def test_a_message_too_long_silences_nobody(site_x):
    answer = site_x.client(site_x.owner).post(path(site_x.payer, 'silence'), text='x' * 5001)
    assert answer.status_code == 200 and not fresh(site_x.payer).ban_posts


@pytest.mark.parametrize('page', ['silence', 'unsilence', 'report_to_admins'])
def test_the_pages_refuse_whoever_may_not(site_x, page):
    member, staffer = site_x.client(site_x.member), site_x.client(site_x.owner)
    assert member.post(path(site_x.payer, page)).status_code == 403
    assert staffer.post(path(site_x.staffer, page)).status_code == 403
    assert staffer.post(f'/u/nobody/{page}').status_code == 404


def test_a_banned_owner_silences_nobody(app, site_x):
    from flask_login import login_user

    from app.user.site_moderation_routes import silence_profile
    from werkzeug.exceptions import Forbidden
    with app.test_request_context(path(site_x.payer, 'silence')):
        login_user(site_x.owner)
        site_x.owner.banned = True
        with pytest.raises(Forbidden):
            silence_profile.__wrapped__(site_x.payer.link())
        db.session.rollback()


# --- the report to the admins ---

@UIS
def test_an_owner_reports_an_account_to_the_admins_alone(site_x, ui):
    use(ui)
    client, payer = site_x.client(site_x.owner), site_x.payer
    assert path(payer, 'report_to_admins') in page_of(client, payer)
    form = client.get(path(payer, 'report_to_admins')).get_data(as_text=True)
    assert 'to the admins' in form and 'not what they found' in form and 'report_remote' not in form

    assert client.post(path(payer, 'report_to_admins'), description='').status_code == 200
    assert Report.query.count() == 0
    client.post(path(payer, 'report_to_admins'), reasons=['2'], description='Keeps at it')
    report = Report.query.one()
    assert (report.type, report.status, report.reporter_id, report.suspect_user_id, report.description,
            report.reasons) == (REPORT_TYPE_USER, REPORT_STATE_ESCALATED, site_x.owner.id, payer.id, 'Keeps at it',
                                'Harassment')
    assert fresh(payer).reports == 1
    told = {note.user_id: note for note in Notification.query.filter_by(notif_type=NOTIF_REPORT)}
    assert set(told) == {1, site_x.admin.id}
    assert told[1].title == 'Reported to the admins' and told[1].targets['description'] == 'Keeps at it'

    queue = site_x.client(site_x.admin).get('/admin/reports?status=escalated').get_data(as_text=True)
    assert f'report_{report.id}' in queue and 'Keeps at it' in queue


@UIS
@pytest.mark.parametrize('kind', ['post', 'comment'])
def test_a_post_or_comment_is_reported_from_its_menu_and_linked_in_the_queue(site_x, ui, kind):
    use(ui)
    client, payer = site_x.client(site_x.owner), site_x.payer
    post = make_post(site_x.world.community_x, payer, 'https://test.piefed.local/post/77', title='The rude post')
    reply = make_post_reply(post, payer, 'The rude comment')
    about, menu = (post, f'/post/{post.id}/options_menu') if kind == 'post' else \
        (reply, f'/post/{post.id}/comment/{reply.id}/options_menu')
    link = path(payer, 'report_to_admins', f'?{kind}={about.id}')
    assert link in client.get(menu).get_data(as_text=True)
    assert 'report_to_admins' not in site_x.client(site_x.member).get(menu).get_data(as_text=True)

    client.post(link, description='Look at this')
    report = Report.query.one()
    assert report.suspect_post_id is None and report.suspect_post_reply_id is None
    queue = site_x.client(site_x.admin).get('/admin/reports').get_data(as_text=True)
    assert ('The rude post' if kind == 'post' else 'The rude comment') in queue
    assert (f'/post/{post.id}' if kind == 'post' else f'/comment/{reply.id}') in queue


def test_content_that_is_not_theirs_or_cannot_be_opened_is_not_found(site_x):
    client, payer, w = site_x.client(site_x.owner), site_x.payer, site_x.world
    others = make_post(w.community_x, site_x.member, 'https://test.piefed.local/post/80')
    hidden = make_post(w.community_x, payer, 'https://test.piefed.local/post/81')
    hidden.visibility = 'followers'
    gone = make_post(w.community_x, payer, 'https://test.piefed.local/post/82')
    gone.deleted = True
    waiting = make_post(w.community_y, payer, 'https://test.piefed.local/post/83')
    waiting.status = POST_STATUS_REVIEWING
    held = make_post(w.community_x, payer, 'https://test.piefed.local/post/84')
    held.status = POST_STATUS_REVIEWING
    db.session.commit()
    for query in (f'?post={others.id}', f'?post={hidden.id}', f'?post={gone.id}', f'?post={waiting.id}', '?post=x',
                  '?comment=999999'):
        assert client.get(path(payer, 'report_to_admins', query)).status_code == 404, query
    assert client.get(path(payer, 'report_to_admins', f'?post={held.id}')).status_code == 200


def test_somebody_whose_reports_are_ignored_is_not_reported(site_x):
    site_x.payer.reports = -1
    db.session.commit()
    answer = site_x.client(site_x.owner).post(path(site_x.payer, 'report_to_admins'), description='Again')
    assert answer.status_code == 302 and Report.query.count() == 0


def test_an_admin_is_offered_the_silence_and_no_report_to_themselves(site_x):
    client = site_x.client(site_x.admin)
    page = page_of(client, site_x.payer)
    assert path(site_x.payer, 'silence') in page and 'report_to_admins' not in page
    assert client.post(path(site_x.payer, 'report_to_admins')).status_code == 403


# --- what the owner is told ---

def _told(person):
    return Notification.query.filter_by(user_id=person.id, subtype='report_to_admins_closed').all()


@pytest.mark.parametrize('close, status', [
    (lambda report, admin: resolve_report(report, False, admin, 'Alt of a banned account'), REPORT_STATE_RESOLVED),
    (ignore_report, REPORT_STATE_DISCARDED),
    (delete_report, REPORT_STATE_ESCALATED),
], ids=['resolved', 'ignored', 'deleted'])
def test_the_owner_is_told_it_was_dealt_with_and_not_how(site_x, close, status):
    report = site_moderation.report_to_admins(site_x.owner, site_x.payer, 'Spam', 'words')
    close(report, site_x.admin)
    assert report.status == status
    note, = _told(site_x.owner)
    assert note.notif_type == NOTIF_MODERATION and note.author_id is None
    assert note.title == f'The admins have dealt with your report about {site_x.payer.display_name()}'
    assert note.url == f'/u/{site_x.payer.link()}' and note.targets == {'gen': '0'}
    assert fresh(site_x.owner).unread_notifications == 1
    page = site_x.client(site_x.owner).get('/notifications').get_data(as_text=True)
    assert 'dealt with your report' in page and 'banned account' not in page and 'siteadmin' not in page


def test_the_owner_is_told_once_for_each_closing(site_x):
    report = site_moderation.report_to_admins(site_x.owner, site_x.payer, 'Spam', 'words')
    ignore_report(report, site_x.admin)
    resolve_report(report, False, site_x.admin)
    delete_report(report, site_x.admin)
    assert len(_told(site_x.owner)) == 1
    other = site_moderation.report_to_admins(site_x.owner, site_x.member, 'Spam', 'words')
    resolve_report(other, False, site_x.admin)
    reopen_report(other, site_x.admin)
    resolve_report(other, False, site_x.admin)
    assert len(_told(site_x.owner)) == 3


def test_an_ordinary_report_tells_its_reporter_nothing(site_x):
    report = _report_about(site_x.payer)
    resolve_report(report, False, site_x.admin)
    assert Notification.query.filter_by(subtype='report_to_admins_closed').count() == 0


def test_an_expired_role_protects_nobody(site_x):
    lapsed = scoped_holder(site_x.world, 'xlapsed', site_x.world.x, 'approve registrations',
                           expires_at=utcnow() - timedelta(minutes=1))
    lapsed.site_domain_id = site_x.world.x.id
    db.session.commit()
    assert site_moderation.may_silence(site_x.owner, lapsed)
