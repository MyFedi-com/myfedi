"""The admin audit (app.admin.audit): what a save of an admin page changes, and the modlog entries it writes.
A save of the Federation page changes only what the text changed, and a line may carry its reason after `#`. Each domain
blocked, unblocked, allowed or disallowed is an entry, and a save of a settings page writes one entry naming each value
that changed, or none when nothing did. Instance edits, registration decisions and CMS pages are logged too. All are
for admins only.
"""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from app import cache, db
from app.admin.audit import allowlist_text, blocklist_text, log_settings_changes, parse_list, setting_changes, \
    settings_snapshot, sync_allowlist, sync_blocklist
from app.models import AllowedInstances, BannedInstances, ModLog, Site
from app.utils import instance_allowed, instance_banned, set_setting
from tests.test_admin_federation import _federation_payload, _seed, _settings_admin, csrf, login

pytestmark = pytest.mark.usefixtures('site')

EARLIER = datetime(2026, 1, 2, 3, 4, 5)


@pytest.fixture(autouse=True)
def no_memoized_answers():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin(app, db_session):
    instance, _ordinary = _seed()
    user = _settings_admin(instance)
    client = app.test_client()
    login(client, user)
    return type('Admin', (), dict(user=user, client=client, token=csrf(app, client)))


def _save_federation(admin, **overrides):
    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = admin.client.post('/admin/federation', data=_federation_payload(admin.token, **overrides))
    assert response.status_code == 200
    db.session.expire_all()


def _entries(action=None):
    query = ModLog.query.order_by(ModLog.id)
    return [entry for entry in query if action is None or entry.action == action]


def _block(domain, reason=None, initiator='earlier', created_at=EARLIER):
    row = BannedInstances(domain=domain, reason=reason, initiator=initiator, created_at=created_at)
    db.session.add(row)
    db.session.commit()
    return row


def test_parse_list_normalises_and_keeps_reasons():
    text = 'Spam.EXAMPLE  # spam waves\n\n  https://Bad.example/inbox \nquiet.example #\nspam.example # again\n' \
           + 'long.example # ' + 'x' * 300
    listed = parse_list(text)
    assert list(listed) == ['spam.example', 'bad.example', 'quiet.example', 'long.example']
    assert listed['spam.example'] == 'spam waves', 'a domain listed twice keeps its first line'
    assert listed['bad.example'] == '' and listed['quiet.example'] == ''
    assert len(listed['long.example']) == 256
    assert parse_list('') == {} and parse_list(None) == {}
    assert parse_list('# only a comment\n   ') == {}


def test_the_page_shows_each_block_with_its_reason(admin):
    _block('first.example', reason='harassment')
    _block('second.example')
    db.session.add(AllowedInstances(domain='friend.example'))
    db.session.commit()

    assert blocklist_text() == 'first.example  # harassment\nsecond.example'
    assert allowlist_text() == 'friend.example'
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        admin.client.get('/admin/federation')
    form = render.call_args.kwargs['form']
    assert form.blocklist.data == 'first.example  # harassment\nsecond.example'
    assert form.allowlist.data == 'friend.example'
    assert 'A reason can follow a #' in form.blocklist.description


def test_a_save_keeps_each_unchanged_block_as_it_was(admin):
    kept = _block('kept.example', reason='spam', initiator='alice')
    kept_id = kept.id

    _save_federation(admin, blocklist=blocklist_text())

    row = BannedInstances.query.one()
    assert (row.id, row.domain, row.reason, row.initiator, row.created_at) == \
        (kept_id, 'kept.example', 'spam', 'alice', EARLIER)
    assert _entries('defederate') == [] and _entries('undo_defederate') == []


def test_a_save_adds_removes_and_changes_reasons_and_logs_each(admin):
    _block('stays.example', reason='old reason')
    _block('goes.example')

    _save_federation(admin, blocklist='stays.example # new reason\nnew.example # spam waves\nplain.example')

    rows = {row.domain: row for row in BannedInstances.query.all()}
    assert set(rows) == {'stays.example', 'new.example', 'plain.example'}
    assert rows['stays.example'].reason == 'new reason' and rows['stays.example'].created_at == EARLIER
    assert rows['new.example'].reason == 'spam waves' and rows['new.example'].initiator == 'settingsadmin'
    assert rows['plain.example'].reason is None
    assert rows['new.example'].created_at > EARLIER + timedelta(days=1)

    assert [(e.link_text, e.reason) for e in _entries('defederate')] == \
        [('new.example', 'spam waves'), ('plain.example', '')]
    assert [e.link_text for e in _entries('undo_defederate')] == ['goes.example']
    assert [(e.link_text, e.reason) for e in _entries('edit_defederation')] == [('stays.example', 'new reason')]
    for entry in _entries():
        assert entry.user_id == admin.user.id and entry.public is False


def test_a_reason_can_be_cleared(admin):
    _block('quiet.example', reason='was noisy')
    _save_federation(admin, blocklist='quiet.example')
    assert BannedInstances.query.one().reason is None
    assert [(e.link_text, e.reason) for e in _entries('edit_defederation')] == [('quiet.example', '')]


def test_a_domain_taken_off_the_blocklist_is_no_longer_blocked_at_once(admin):
    _block('pardoned.example')
    assert instance_banned('pardoned.example') is True  # memoised now, so the save has to clear it

    _save_federation(admin, blocklist='')

    assert instance_banned('pardoned.example') is False


def test_duplicate_rows_are_folded_into_one(admin):
    first = _block('twice.example', reason='first')
    _block('twice.example', reason='second')

    _save_federation(admin, blocklist='twice.example # first')

    assert [(row.id, row.reason) for row in BannedInstances.query.all()] == [(first.id, 'first')]
    assert _entries('undo_defederate') == [] and _entries('edit_defederation') == []


def test_subscription_blocks_are_left_to_the_subscription(admin):
    """Only the admin's own blocks are in the textarea."""
    from app.models import DefederationSubscription
    subscription = DefederationSubscription(domain='lists.example')
    db.session.add(subscription)
    db.session.commit()
    db.session.add(BannedInstances(domain='listed.example', subscription_id=subscription.id))
    db.session.commit()

    with patch('app.shared.admin.download_defeds'):
        _save_federation(admin, blocklist='mine.example', defederation_subscription='lists.example')

    assert [e.link_text for e in _entries('defederate')] == ['mine.example']
    assert _entries('undo_defederate') == []


def test_the_allowlist_changes_only_what_the_text_changed(admin):
    db.session.add_all([AllowedInstances(domain='friend.example'), AllowedInstances(domain='gone.example'),
                        AllowedInstances(domain='friend.example')])
    db.session.commit()
    friend_id = AllowedInstances.query.filter_by(domain='friend.example').order_by(AllowedInstances.id).first().id
    assert instance_allowed('gone.example') is True

    _save_federation(admin, allowlist='Friend.example\nnew.example')

    assert sorted((row.id == friend_id, row.domain) for row in AllowedInstances.query.all()) == \
        [(False, 'new.example'), (True, 'friend.example')]
    assert [e.link_text for e in _entries('allow_instance')] == ['new.example']
    assert [e.link_text for e in _entries('disallow_instance')] == ['gone.example']
    assert instance_allowed('gone.example') is False


def test_the_sync_functions_report_what_they_did(admin):
    _block('a.example')
    assert sync_blocklist('b.example # why', admin.user) == (['b.example'], ['a.example'], [])
    assert sync_blocklist('b.example # why', admin.user) == ([], [], [])
    assert sync_allowlist('c.example', admin.user) == (['c.example'], [])
    assert sync_allowlist('', admin.user) == ([], ['c.example'])


def test_setting_changes_names_each_value_that_differs():
    before = {('site', 'registration_mode'): 'Open', ('setting', 'was_unset'): None, ('site', 'updated'): 1, ('setting', 'use_allowlist'): False,
              ('default domain', 'sidebar'): 'x' * 61, ('site', 'private_key'): 'old', ('domain sister.example', 'name'): 'A',
              ('federation', 'defederation subscriptions'): [], ('setting', 'unchanged'): 'same'}
    after = {('site', 'registration_mode'): 'Closed', ('setting', 'was_unset'): '', ('site', 'updated'): 2, ('setting', 'use_allowlist'): True,
             ('default domain', 'sidebar'): 'short', ('site', 'private_key'): 'new', ('domain sister.example', 'name'): '',
             ('federation', 'defederation subscriptions'): ['lists.example'], ('setting', 'unchanged'): 'same',
             ('setting', 'brand_new'): 'value'}
    assert setting_changes(before, after) == [
        'sidebar changed',
        'domain sister.example name: A → (blank)',
        'defederation subscriptions: [] → ["lists.example"]',
        'brand_new: (blank) → value',
        'use_allowlist: false → true',
        'private_key changed',
        'registration_mode: Open → Closed',
    ]


def test_a_snapshot_reads_settings_the_way_they_are_stored(app, db_session):
    set_setting('audit_probe', {'nested': 1})
    set_setting('allow_votes', True)
    from app.models import Settings
    db.session.add(Settings(name='raw_probe', value='not json'))
    db.session.commit()
    snapshot = settings_snapshot()
    assert snapshot[('setting', 'audit_probe')] == {'nested': 1}
    assert snapshot[('setting', 'raw_probe')] == 'not json'
    assert ('site', 'blocked_phrases') in snapshot and ('site', 'id') in snapshot
    assert any(where == 'default domain' for where, _name in snapshot)


def test_a_federation_save_logs_its_settings_changes(admin):
    _save_federation(admin)   # the first save stores each setting the page has: logged, as it is a change
    first = _entries('edit_settings')
    assert len(first) == 1 and 'auto_add_remote_communities: (blank) → false' in first[0].reason

    _save_federation(admin, federation_mode='allowlist', blocked_phrases='buy now', require_signed_fetch='y')

    (_first, entry) = _entries('edit_settings')
    assert entry.link == 'admin/federation' and entry.link_text == 'Federation' and entry.public is False
    assert entry.reason.split('; ') == ['use_allowlist: false → true', 'blocked_phrases: (blank) → buy now',
                                        'require_signed_fetch: false → true']


def test_a_save_that_changes_nothing_writes_no_entry(admin):
    _save_federation(admin)
    _entries_before = len(_entries('edit_settings'))
    _save_federation(admin)
    assert len(_entries('edit_settings')) == _entries_before


def test_log_settings_changes_returns_what_it_logged(admin):
    before = settings_snapshot()
    site = db.session.get(Site, 1)
    site.blocked_phrases = 'probe phrase'
    db.session.commit()
    changes = log_settings_changes(admin.user, 'Probe', 'admin/misc', before)
    assert changes == ['blocked_phrases: (blank) → probe phrase']
    assert log_settings_changes(admin.user, 'Probe', 'admin/misc', settings_snapshot()) == []


def test_the_entries_are_admin_only_even_with_a_public_modlog(admin):
    set_setting('public_modlog', True)
    _save_federation(admin, blocklist='public.example', blocked_phrases='spam')
    assert {e.action for e in _entries()} >= {'defederate', 'edit_settings'}
    assert all(e.public is False for e in _entries())
    for action in ('edit_settings', 'defederate', 'undo_defederate', 'edit_defederation', 'allow_instance',
                   'disallow_instance'):
        assert action in ModLog.admin_only_actions and action in ModLog.action_map


def test_a_site_profile_save_is_logged(admin_site_profile_admin_client):
    from tests.test_admin_site_profile import _post
    client, token = admin_site_profile_admin_client
    response, _render = _post(client, token, name='Renamed Instance')
    assert response.status_code == 302

    (entry,) = _entries('edit_settings')
    assert entry.link_text == 'Site profile' and entry.link.startswith('admin/site?domain=')
    assert 'name: ' in entry.reason and '→ Renamed Instance' in entry.reason


def test_a_sisters_misc_save_is_logged_for_that_domain(admin_domain_branding_admin, admin_domain_branding_domains):
    from tests.test_admin_misc_tenant import post
    shop = admin_domain_branding_domains['shop']
    response = post(admin_domain_branding_admin, shop, enable_downvotes='n', default_filter='', max_album_images='')
    assert response.status_code == 200

    (entry,) = _entries('edit_settings')
    assert (entry.link_text, entry.link, entry.site_domain_id) == ('Misc settings', f'admin/misc?domain={shop.id}', shop.id)
    assert f'domain {shop.domain} enable_downvotes: (blank) → false' in entry.reason.split('; ')


def test_an_instance_chooser_save_is_logged(admin_domain_branding_admin, admin_domain_branding_domains):
    from tests.test_admin_tenant_pages import post
    response = post(admin_domain_branding_admin, '/admin/instance_chooser', domain='0', enable_instance_chooser='y',
                    elevator_pitch='Ours', number_of_admins='2', main_instance_list='list.example')
    assert response.status_code == 200

    (entry,) = _entries('edit_settings')
    assert entry.link_text == 'Instance chooser' and entry.link.startswith('admin/instance_chooser?domain=')
    assert 'elevator_pitch: (blank) → Ours' in entry.reason.split('; ')
    assert 'main_instance_list: (blank) → list.example' in entry.reason.split('; ')


def test_closing_the_instance_is_logged(app, db_session, redis_double):
    instance, _ordinary = _seed()
    admin = _settings_admin(instance)
    db.session.get(Site, 1).registration_mode = 'Open'
    db.session.commit()
    client = app.test_client()
    login(client, admin)
    token = csrf(app, client)

    with patch('app.admin.routes.render_template', return_value='rendered'):
        client.post('/admin/misc', data={'announcement': 'we are closing', 'close_submit': 'Close instance',
                                         'csrf_token': token})

    (entry,) = _entries('edit_settings')
    assert entry.link_text == 'Close the instance'
    assert 'registration_mode: Open → Closed' in entry.reason.split('; ')
    assert 'announcement: (blank) → we are closing' in entry.reason.split('; ')


@pytest.fixture
def staff(admin):
    from tests.factories import grant_permission
    for permission in ('manage remote instances', 'edit cms pages', 'approve registrations'):
        grant_permission(admin.user, permission)
    return admin


def _post_as(staff, path, **data):
    with patch('app.admin.routes.render_template', return_value='rendered'):
        response = staff.client.post(path, data={'csrf_token': staff.token, **data})
    db.session.expire_all()
    return response


def test_an_instance_edit_logs_what_it_changed(staff):
    from tests.factories import make_instance
    remote = make_instance('remote.example')
    remote.inbox = 'https://remote.example/inbox'
    db.session.commit()
    form = {'inbox': 'https://remote.example/inbox', 'posting_warning': '', 'admin_note': '', 'popular': 'y'}

    assert _post_as(staff, f'/admin/instance/{remote.id}/edit', trusted='y', admin_note='slow to answer',
                    **{k: v for k, v in form.items() if k != 'admin_note'}).status_code == 302

    (entry,) = _entries('edit_instance')
    assert (entry.link, entry.link_text) == (f'admin/instance/{remote.id}/edit', 'remote.example')
    assert entry.reason.split('; ') == ['admin_note: (blank) → slow to answer', 'trusted: false → true']

    _post_as(staff, f'/admin/instance/{remote.id}/edit', trusted='y', **{**form, 'admin_note': 'slow to answer'})
    assert len(_entries('edit_instance')) == 1, 'a save that changes nothing writes no entry'


def _applicant(name):
    from app.models import UserRegistration
    from app.models import Instance
    from tests.factories import make_user
    local = Instance.query.filter_by(domain='test.piefed.local').one()
    user = make_user(local, name, local=True)
    user.verified = False
    db.session.add(UserRegistration(user_id=user.id, answer='because', status=0))
    db.session.commit()
    return user


def test_approving_a_registration_is_logged(staff):
    applicant = _applicant('newcomer')
    _post_as(staff, f'/admin/approve_registrations/{applicant.id}/approve')
    (entry,) = _entries('approve_registration')
    assert (entry.target_user_id, entry.link_text, entry.public) == (applicant.id, 'newcomer', False)
    assert entry.link == f'u/{applicant.link()}'


def test_denying_a_registration_is_logged_by_name(staff):
    applicant = _applicant('refused')
    applicant_id = applicant.id
    _post_as(staff, f'/admin/approve_registrations/{applicant_id}/deny')
    (entry,) = _entries('deny_registration')
    assert (entry.target_user_id, entry.link_text, entry.link) == (None, 'refused', '')
    from app.models import User
    assert db.session.get(User, applicant_id) is None


def test_cms_pages_added_edited_and_deleted_are_logged(staff):
    from app.models import CmsPage
    with patch('app.cms.cache.delete_memoized'):
        _post_as(staff, '/admin/pages/add', url='/rules', title='The rules', body='be kind')
        page = CmsPage.query.filter_by(url='/rules').one()
        _post_as(staff, f'/admin/pages/{page.id}/edit', url='/rules', title='House rules', body='be kind',
                 in_footer='y')
        _post_as(staff, f'/admin/pages/{page.id}/edit', url='/rules', title='House rules', body='be kind',
                 in_footer='y')
        _post_as(staff, f'/admin/pages/{page.id}/edit', url='/rules', title='House rules', body='be very kind',
                 in_footer='y')
        _post_as(staff, f'/admin/pages/{page.id}/delete')

    (added,) = _entries('add_cms_page')
    assert (added.link, added.link_text) == (f'admin/pages/{page.id}/edit', 'The rules')
    edits = _entries('edit_cms_page')
    assert [entry.reason.split('; ') for entry in edits] == [
        ['in_footer: false → true', 'title: The rules → House rules'],
        ['body: be kind → be very kind'],
    ], 'an unchanged save is not logged; the rendered body, edit time and editor are not changes of their own'
    (deleted,) = _entries('delete_cms_page')
    assert (deleted.link_text, deleted.reason) == ('House rules', '/rules')
