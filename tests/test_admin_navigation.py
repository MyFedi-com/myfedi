"""The admin navigation and the admin home page.

`SECTIONS` in app/admin/navigation.py is the one list behind the row of sections, the current section's pages below it
and the base layout's Admin dropdown. The home page starts with a card for each queue the admin may work: open reports,
those escalated to admins, and sign-ups waiting for approval."""
import re

import pytest
from flask import url_for

from app import db
from app.admin.navigation import LINK_IDS, SECTIONS, admin_sections
from app.constants import REPORT_STATE_ESCALATED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED
from app.models import Report, Site, UserRegistration
from app.storefront import clear_domain_cache
from tests.conftest import forget_login
from tests.factories import grant_permission, make_user

pytestmark = pytest.mark.usefixtures('site')

# every page the menus this list replaced linked to: none may be lost
OLD_MENUS = {
    'admin.admin_site', 'admin.admin_themes', 'admin.admin_misc', 'admin.admin_domains', 'admin.admin_instance_chooser',
    'admin.admin_communities', 'admin.admin_topics', 'admin.admin_users', 'admin.admin_media',
    'admin.admin_approve_registrations', 'admin.admin_referrals', 'admin.admin_content', 'admin.admin_reports',
    'admin.admin_votes', 'admin.admin_payments', 'admin.admin_cms_pages', 'admin.admin_connections',
    'admin.admin_emoji', 'admin.admin_federation', 'admin.admin_federation_discovery', 'admin.admin_instances',
    'admin.messaging', 'admin.admin_activities', 'admin.admin_roles', 'admin.admin_federation_relays',
    'admin.admin_blocked_images', 'main.modlog', 'dev.tools',
}


def _pages():
    return [page for section in SECTIONS for page in section.pages]


# pages the replaced menus never had
NEW_PAGES = {'admin.admin_sign_up_blocks', 'admin.admin_hidden_posts', 'admin.admin_watched_words'}


def test_every_page_of_the_old_menus_is_in_the_one_list():
    assert {page.endpoint for page in _pages()} == OLD_MENUS | NEW_PAGES


def test_each_page_is_listed_once_and_has_its_own_link_id():
    endpoints = [page.endpoint for page in _pages()]
    assert len(endpoints) == len(set(endpoints))
    assert set(LINK_IDS) == set(endpoints)
    assert len(set(LINK_IDS.values())) == len(LINK_IDS)


def test_six_sections():
    assert [section.key for section in SECTIONS] == ['moderation', 'people', 'content', 'site', 'federation',
                                                     'payments']


def _client(app, user):
    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def _menu(html):
    """Every admin menu in the page: a correct page has one."""
    return re.findall(r'<nav class="admin_menu.*?</nav>', html, re.S)


def test_a_page_that_had_both_menus_shows_one(app, admin_client):
    html = admin_client[0].get('/admin/reports').get_data(as_text=True)
    assert len(_menu(html)) == 1
    assert 'id="typeTab"' not in html and 'Admin navigation' not in html


def test_the_current_section_lists_its_pages_and_marks_the_page(app, admin_client):
    (menu,) = _menu(admin_client[0].get('/admin/instances').get_data(as_text=True))
    assert re.search(r'class="nav-link active" id="admin-section-federation"[^>]*aria-current="true"', menu)
    assert re.search(r'class="nav-link active" id="instances-tab"[^>]*aria-current="page"', menu)
    shown = re.findall(r'id="([a-z-]+-tab)"', menu)
    assert shown == ['federation-tab', 'discovery-tab', 'relays-tab', 'instances-tab', 'activities-tab']


def test_an_edit_page_marks_its_list_by_path(app, admin_client):
    """The user edit page sets no active_child: the longest path a page owns decides."""
    client, local, _remote = admin_client
    someone = make_user(local, 'someone', local=True)
    (menu,) = _menu(client.get(f'/admin/user/{someone.id}/edit').get_data(as_text=True))
    assert re.search(r'class="nav-link active" id="users-tab"', menu)
    assert re.search(r'class="nav-link active" id="admin-section-people"', menu)


def _as_founder(app, path):
    """A pushed request context for `path` with user 1 logged in. The caller pops it."""
    from flask_login import login_user
    from app.models import User
    context = app.test_request_context(path)
    context.push()
    login_user(db.session.get(User, 1))
    return context


def test_the_longest_prefix_wins(app, admin_client):
    context = _as_founder(app, '/admin/votes_for_noone')
    try:
        (current,) = [page for section in admin_sections() for page in section.pages if page.current]
        assert current.id == 'votes-tab'
        assert not any(section.current for section in admin_sections(path='/admin/usersomething'))
    finally:
        context.pop()
        forget_login()


def test_the_home_page_is_home(app, admin_client):
    html = admin_client[0].get('/admin/').get_data(as_text=True)
    (menu,) = _menu(html)
    assert re.search(r'class="nav-link active" id="admin-section-home" [^>]*aria-current="page"', menu)
    assert 'admin_pages' not in menu
    assert re.search(r'<h3 id="pages-heading">Admin pages</h3>', html)
    with app.test_request_context('/admin/'):
        urls = {page.endpoint: url_for(page.endpoint) for page in _pages()}
    for endpoint, url in urls.items():
        # dev tools show only in debug, and the two registration queues only in the registration modes that use them
        if endpoint not in ('dev.tools', 'admin.admin_approve_registrations', 'admin.admin_referrals'):
            assert f'href="{url}"' in html, endpoint


def test_a_holder_sees_only_the_pages_they_may_open(app, admin_client):
    _client_, local, _remote = admin_client
    mailer = make_user(local, 'mailer', local=True)
    mailer.verified = True
    db.session.commit()
    grant_permission(mailer, 'send newsletter')

    html = _client(app, mailer).get('/admin/messaging').get_data(as_text=True)

    (menu,) = _menu(html)
    assert re.findall(r'id="admin-section-([a-z]+)"', menu) == ['home', 'moderation', 'people']
    assert re.findall(r'id="([a-z-]+-tab)"', menu) == ['messaging-tab']
    dropdown = html[html.index('admin_menu_parent'):]
    dropdown = dropdown[:dropdown.index('</ul>')]
    assert re.findall(r'href="([^"]+)">([^<]+)</a>', dropdown)[1:] == [('/modlog', 'Moderation'),
                                                                     ('/admin/messaging', 'People')]


def test_dev_tools_only_in_debug(app, admin_client, monkeypatch):
    context = _as_founder(app, '/admin/')
    try:
        monkeypatch.setattr(app, 'debug', False)
        assert 'dev-tools-tab' not in [page.id for section in admin_sections() for page in section.pages]
        monkeypatch.setattr(app, 'debug', True)
        assert 'dev-tools-tab' in [page.id for section in admin_sections() for page in section.pages]
    finally:
        context.pop()
        forget_login()


def test_a_visitor_gets_no_roles_page(app, admin_client):
    with app.test_request_context('/admin/'):
        forget_login()
        assert not any(page.endpoint == 'admin.admin_roles' and page.visible(None) for page in _pages())


def _report(status):
    db.session.add(Report(reasons='spam', description='', status=status, type=1, source_instance_id=1, reporter_id=1))
    db.session.commit()


def _cards(html):
    """Each home page card's queue and count."""
    return {key: int(count) for key, count in
            re.findall(r'id="work-([a-z]+)">.*?<p class="display-6 mb-2">(\d+)</p>', html, re.S)}


def test_the_home_page_counts_the_work_waiting(app, admin_client):
    client, local, _remote = admin_client
    for status in (REPORT_STATE_NEW, REPORT_STATE_NEW, REPORT_STATE_ESCALATED, REPORT_STATE_RESOLVED):
        _report(status)
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    applicant = make_user(local, 'applicant', local=True)
    db.session.add(UserRegistration(user_id=applicant.id, answer='hello', status=0))
    approved = make_user(local, 'approved', local=True)
    db.session.add(UserRegistration(user_id=approved.id, answer='hi', status=1))
    db.session.commit()
    clear_domain_cache()

    html = client.get('/admin/').get_data(as_text=True)

    assert _cards(html) == {'reports': 3, 'escalated': 1, 'registrations': 1}
    assert 'href="/admin/reports" class="card-link">Open the report queue</a>' in html
    assert 'href="/admin/reports?status=escalated" class="card-link">Show escalated reports</a>' in html
    assert 'href="/admin/approve_registrations" class="card-link">Review applications</a>' in html
    assert html.index('Waiting for you') < html.index('Resource usage')


def test_no_sign_up_card_where_sign_ups_need_no_approval(app, admin_client):
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()
    clear_domain_cache()
    assert set(_cards(admin_client[0].get('/admin/').get_data(as_text=True))) == {'reports', 'escalated'}


def test_a_holder_without_a_queue_sees_no_cards(app, admin_client):
    _client_, local, _remote = admin_client
    mailer = make_user(local, 'mailer2', local=True)
    mailer.verified = True
    db.session.commit()
    grant_permission(mailer, 'send newsletter')
    _report(REPORT_STATE_NEW)

    html = _client(app, mailer).get('/admin/').get_data(as_text=True)

    assert _cards(html) == {} and 'Waiting for you' not in html


def test_the_approval_queue_lists_what_the_card_counts(app, admin_client):
    client, local, _remote = admin_client
    db.session.get(Site, 1).registration_mode = 'RequireApplication'
    for name in ('first', 'second'):
        user = make_user(local, name, local=True)
        db.session.add(UserRegistration(user_id=user.id, answer='hello', status=0))
    db.session.commit()
    clear_domain_cache()
    queue = client.get('/admin/approve_registrations').get_data(as_text=True)
    assert queue.index('first') < queue.index('second')
    assert _cards(client.get('/admin/').get_data(as_text=True))['registrations'] == 2
