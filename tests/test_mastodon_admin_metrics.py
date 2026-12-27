"""Mastodon's admin dashboard (app.mastodon.admin_metrics) and the trends (app.mastodon.trends, app.reads.trends),
computed from PieFed's rows, each within what the person asking may see.
"""
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import db
from app.constants import POST_TYPE_LINK, REPORT_STATE_NEW, REPORT_TYPE_USER
from app.models import Language, Post, PostBoost, PostVote, Report, Role, RolePermission, SiteDomain, Tag, User, \
    UserFollower, utcnow
from app.oauth_server import admin_scopes, tokens
from app.shared.report import resolve_report
from app.storefront import clear_domain_cache
from app.utils import set_setting
from tests.factories import grant_role, limit_role, make_community, make_instance, make_post, make_post_reply, \
    make_user

ADMIN_SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    staff = _role('Dashboard', 'administer all users', 'change instance settings')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('Admin app', ['https://app.example/cb'], ADMIN_SCOPES, None)
    staffer = make_user(None, 'dmstaff', local=True)
    grant_role(staffer, staff)
    author = make_user(None, 'dmauthor', local=True)
    author.interface_language = 'en'
    fan = make_user(None, 'dmfan', local=True)
    community = make_community('dmcommunity')
    community.show_all = True
    remote = make_instance('far.example.test')
    stranger = make_user(remote, 'dmstranger')
    pie = Tag(name='pie', display_as='Pie')
    english = Language.query.filter_by(code='en').first() or Language(code='en', name='English')
    db.session.add_all([pie, english])
    db.session.commit()
    return SimpleNamespace(staff=staff, staffer=staffer, author=author, fan=fan, community=community, remote=remote,
                           stranger=stranger, pie=pie, english=english, registered=registered, app=app,
                           client=app.test_client(), token=tokens.issue_token(registered, staffer, ADMIN_SCOPES)[0])


def _post(world, author, *tags, url=None):
    post = make_post(world.community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}')
    post.tags.extend(tags)
    post.url = url
    post.language_id = world.english.id
    db.session.commit()
    return post


def _call(world, path, body=None, token=None, method='post'):
    return getattr(world.client, method)(path, json=body, headers={'Authorization': f'Bearer {token or world.token}'})


def _today():
    """Today on the clock the rows are stamped with (app.utils.utcnow, naive UTC). `date.today()` is the machine's local
    day, which west of UTC would end the window a day before rows made this evening.
    """
    return utcnow().date().isoformat()


def _window(**extra):
    return {'start_at': (utcnow().date() - timedelta(days=2)).isoformat(), 'end_at': _today(), **extra}


def _measures(world, *keys, token=None, **extra):
    response = _call(world, '/api/v1/admin/measures', _window(keys=list(keys), **extra), token)
    assert response.status_code == 200, response.get_data(as_text=True)
    return {entry['key']: entry for entry in response.get_json()}


def test_new_and_active_users_count_the_local_accounts(world):
    measured = _measures(world, 'new_users', 'active_users')
    users = measured['new_users']
    assert int(users['total']) >= 3 and len(users['data']) == 3
    # Each account falls in the bucket of the day it was made, read from the row: in a test run across midnight that is
    # not today's.
    by_day = {day['date']: int(day['value']) for day in users['data']}
    assert sum(by_day.values()) == int(users['total'])
    assert by_day[world.fan.created.strftime('%Y-%m-%dT00:00:00.000Z')] >= 1
    assert users['previous_total'] == '0'
    assert int(measured['active_users']['total']) >= 3


def test_interactions_count_votes_comments_and_boosts(world):
    """The baseline has interactions of its own, hence the difference. An author's own vote is not counted."""
    before = int(_measures(world, 'interactions')['interactions']['total'])
    post = _post(world, world.author)
    db.session.add_all([PostVote(user_id=world.fan.id, author_id=world.author.id, post_id=post.id, effect=1),
                        PostVote(user_id=world.staffer.id, author_id=world.author.id, post_id=post.id, effect=-1),
                        PostBoost(user_id=world.fan.id, post_id=post.id)])
    db.session.commit()
    make_post_reply(post, world.fan)
    assert int(_measures(world, 'interactions')['interactions']['total']) - before == 3


def test_reports_opened_and_resolved(world):
    report = Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=world.fan.id, suspect_user_id=world.author.id,
                    status=REPORT_STATE_NEW)
    db.session.add(report)
    db.session.commit()
    resolve_report(report, also_resolve_others=False, actor=world.staffer)
    measured = _measures(world, 'opened_reports', 'resolved_reports')
    assert measured['opened_reports']['total'] == '1' and measured['resolved_reports']['total'] == '1'


def test_tag_measures_count_readable_posts(world):
    _post(world, world.author, world.pie)
    _post(world, world.author, world.pie)
    _post(world, world.fan, world.pie)
    measured = _measures(world, 'tag_uses', 'tag_accounts', 'tag_servers',
                         tag_uses={'id': str(world.pie.id)}, tag_accounts={'id': str(world.pie.id)},
                         tag_servers={'id': str(world.pie.id)})
    assert (measured['tag_uses']['total'], measured['tag_accounts']['total'], measured['tag_servers']['total']) == \
        ('3', '2', '1')
    world.pie.banned = True
    db.session.commit()
    assert 'tag_uses' not in _measures(world, 'tag_uses', tag_uses={'id': str(world.pie.id)})
    assert 'tag_uses' not in _measures(world, 'tag_uses', tag_uses={'id': 'x'})


def test_instance_measures_are_the_instances_pages(world):
    make_post(world.community, world.stranger, ap_id='https://far.example.test/p/1').image_id = None
    db.session.add_all([UserFollower(local_user_id=world.fan.id, remote_user_id=world.stranger.id, is_inward=False,
                                     is_accepted=True),
                        UserFollower(local_user_id=world.author.id, remote_user_id=world.stranger.id, is_inward=True,
                                     is_accepted=True),
                        Report(reasons='x', type=REPORT_TYPE_USER, reporter_id=world.stranger.id,
                               suspect_user_id=world.author.id, source_instance_id=world.remote.id)])
    db.session.commit()
    keys = ('instance_accounts', 'instance_statuses', 'instance_media_attachments', 'instance_reports',
            'instance_follows', 'instance_followers', 'instance_nonsense')
    measured = _measures(world, *keys, **{key: {'domain': 'FAR.example.test'} for key in keys})
    assert {key: measured[key]['total'] for key in measured} == {
        'instance_accounts': '1', 'instance_statuses': '1', 'instance_media_attachments': '0', 'instance_reports': '1',
        'instance_follows': '1', 'instance_followers': '1'}
    assert _measures(world, 'instance_accounts', instance_accounts={'domain': 'nowhere.example.test'}) == {}


def test_the_measures_take_mastodons_form_fields(world):
    response = world.client.post('/api/v1/admin/measures', data={
        'keys[]': ['new_users', 'unknown_key'], 'start_at': _today(), 'end_at': _today()},
        headers={'Authorization': f'Bearer {world.token}'})
    assert [entry['key'] for entry in response.get_json()] == ['new_users']


@pytest.mark.parametrize('window', [{}, {'start_at': 'x', 'end_at': '2026-01-01'},
                                    {'start_at': '2026-02-01', 'end_at': '2026-01-01'},
                                    {'start_at': '2024-01-01', 'end_at': '2026-01-01'}])
def test_a_bad_window_is_refused(world, window):
    assert _call(world, '/api/v1/admin/measures', {'keys': ['new_users'], **window}).status_code == 422
    assert _call(world, '/api/v1/admin/dimensions', {'keys': ['languages'], **window}).status_code == 422
    assert _call(world, '/api/v1/admin/retention', window).status_code == 422


def test_a_domain_scoped_admin_counts_their_domain_alone(world):
    x = SiteDomain(domain='x.dm.example.test', scheme='https', federates=True)
    db.session.add(x)
    db.session.commit()
    clear_domain_cache()
    homed = make_user(None, 'dmxhomed', local=True)
    homed.site_domain_id = x.id
    db.session.commit()
    scoped = limit_role(_role('XOnly', 'administer all users'), x)
    set_setting(admin_scopes.SETTING, scoped.id)
    holder = make_user(None, 'dmxadmin', local=True)
    holder.site_domain_id = x.id
    db.session.commit()
    grant_role(holder, scoped)
    token = tokens.issue_token(world.registered, holder, ADMIN_SCOPES)[0]
    measured = _measures(world, 'new_users', 'instance_accounts', token=token,
                         instance_accounts={'domain': 'far.example.test'})
    assert measured['new_users']['total'] == '2' and 'instance_accounts' not in measured
    dimensions = _call(world, '/api/v1/admin/dimensions', _window(keys=['servers', 'software_versions']), token)
    assert dimensions.get_json() == []


def test_the_dashboard_needs_a_role_reaching_it(world):
    nobody = make_user(None, 'dmnobody', local=True)
    token = tokens.issue_token(world.registered, nobody, ADMIN_SCOPES)[0]
    for path in ('measures', 'dimensions', 'retention'):
        assert _call(world, f'/api/v1/admin/{path}', _window(keys=['new_users']), token).status_code == 403
    for path in ('trends/tags', 'trends/statuses', 'trends/links', 'trends/links/publishers'):
        assert _call(world, f'/api/v1/admin/{path}', token=token, method='get').status_code == 403
    assert _call(world, '/api/v1/admin/trends/tags/1/approve', token=token).status_code == 403
    federators = _role('Federators', 'change instance settings')
    set_setting(admin_scopes.SETTING, federators.id)
    grant_role(nobody, federators)
    assert _call(world, '/api/v1/admin/retention', _window(), token).status_code == 403
    assert _call(world, '/api/v1/admin/measures', _window(keys=['new_users']), token).get_json() == []


def test_dimensions(world):
    _post(world, world.author, world.pie)
    make_post(world.community, world.stranger, ap_id='https://far.example.test/p/2').language_id = world.english.id
    world.stranger.num_followers = 7
    db.session.commit()
    keys = ['languages', 'servers', 'space_usage', 'software_versions', 'tag_servers', 'tag_languages',
            'instance_accounts', 'instance_languages', 'sources']
    body = _window(keys=keys, limit='5', tag_servers={'id': str(world.pie.id)},
                   tag_languages={'id': str(world.pie.id)}, instance_accounts={'domain': 'far.example.test'},
                   instance_languages={'domain': 'far.example.test'})
    found = {entry['key']: entry['data'] for entry in _call(world, '/api/v1/admin/dimensions', body).get_json()}
    assert set(found) == set(keys) - {'sources'}
    assert found['languages'][0]['key'] == 'en' and found['languages'][0]['human_key'] == 'English'
    assert {'far.example.test'} <= {entry['key'] for entry in found['servers']}
    assert found['space_usage'][0]['unit'] == 'bytes' and int(found['space_usage'][0]['value']) > 0
    assert {entry['key'] for entry in found['software_versions']} == {'piefed', 'python', 'postgresql'}
    assert found['tag_languages'][0]['key'] == 'en'
    assert found['instance_accounts'] == [{'key': 'dmstranger', 'human_key': 'dmstranger', 'value': '7'}]
    assert found['instance_languages'][0]['value'] == '1'
    unknown = _call(world, '/api/v1/admin/dimensions', _window(keys=['languages'], limit='x')).get_json()
    assert unknown[0]['key'] == 'languages'
    assert _call(world, '/api/v1/admin/dimensions', _window(keys=['tag_servers'], tag_servers={'id': '999999'})
                 ).get_json() == []


def test_a_language_name_unknown_here_is_its_code(world):
    world.author.interface_language = 'zz'
    db.session.commit()
    found = _call(world, '/api/v1/admin/dimensions', _window(keys=['languages'])).get_json()[0]['data']
    assert {'key': 'zz', 'human_key': 'zz', 'value': '1'} in found


def test_retention_by_day_and_by_month(world):
    old = make_user(None, 'dmold', local=True)
    old.created = utcnow() - timedelta(days=2)
    old.last_seen = utcnow() - timedelta(days=2)
    db.session.commit()
    days = _call(world, '/api/v1/admin/retention', _window()).get_json()
    assert [cohort['frequency'] for cohort in days] == ['day'] * 3
    first = days[0]
    assert first['data'][0]['value'] == '1' and first['data'][0]['rate'] == 1.0
    assert first['data'][1]['value'] == '0'
    assert days[1]['data'][0]['rate'] == 0.0
    months = _call(world, '/api/v1/admin/retention', {'start_at': (utcnow().date() - timedelta(days=40)).isoformat(),
                                                      'end_at': _today(), 'frequency': 'month'}).get_json()
    assert all(cohort['frequency'] == 'month' for cohort in months) and len(months) in (2, 3)
    december = _call(world, '/api/v1/admin/retention', {'start_at': '2025-12-01', 'end_at': '2025-12-31',
                                                        'frequency': 'month'}).get_json()
    assert len(december) == 1


def test_retention_of_a_domain_scoped_admin_with_no_domain_is_refused(world, monkeypatch):
    from app.mastodon import admin_metrics
    monkeypatch.setattr(admin_metrics, '_local_accounts', lambda: None)
    assert _call(world, '/api/v1/admin/retention', _window()).status_code == 403
    assert _call(world, '/api/v1/admin/measures', _window(keys=['new_users'])).get_json() == []
    assert _call(world, '/api/v1/admin/dimensions', _window(keys=['languages'])).get_json() == []


def test_reports_measures_of_a_person_seeing_no_queue(world, monkeypatch):
    from app.shared import admin as shared_admin
    monkeypatch.setattr(shared_admin, 'reports', lambda actor, status='open': None)
    assert _measures(world, 'opened_reports') == {}


def test_the_trends_are_the_weeks_readable_posts(world):
    one = _post(world, world.author, world.pie, url='https://news.example.test/a')
    _post(world, world.fan, world.pie, url='https://news.example.test/a')
    one.score = 50
    cake = Tag(name='cake', display_as='cake')
    db.session.add(cake)
    db.session.commit()
    _post(world, world.author, cake)
    tags = world.client.get('/api/v1/trends/tags').get_json()
    assert [tag['name'] for tag in tags][:2] == ['Pie', 'cake']
    assert tags[0]['history'][0]['uses'] == '2' and tags[0]['history'][0]['accounts'] == '2'
    assert len(tags[0]['history']) == 7
    assert world.client.get('/api/v1/trends').get_json()[0]['name'] == 'Pie'
    statuses = world.client.get('/api/v1/trends/statuses?limit=1').get_json()
    assert len(statuses) == 1
    links = world.client.get('/api/v1/trends/links').get_json()
    assert links[0]['url'] == 'https://news.example.test/a' and links[0]['history'][0]['accounts'] == '2'
    assert world.client.get('/api/v1/trends/links?offset=5').get_json() == []
    assert world.client.get('/api/v1/trends/tags?offset=50').get_json() == []


def test_a_post_no_one_may_read_does_not_trend(world):
    world.community.private = True
    world.community.show_all = False
    db.session.commit()
    hidden = _post(world, world.author, world.pie, url='https://secret.example.test/')
    assert 'Pie' not in {tag['name'] for tag in world.client.get('/api/v1/trends/tags').get_json()}
    assert 'https://secret.example.test/' not in {link['url'] for link in
                                                  world.client.get('/api/v1/trends/links').get_json()}
    assert hidden.ap_id not in {status['uri'] for status in world.client.get('/api/v1/trends/statuses').get_json()}


def test_a_link_post_carries_its_card(world):
    post = _post(world, world.author, url='https://news.example.test/b')
    post.type = POST_TYPE_LINK
    db.session.commit()
    link = world.client.get('/api/v1/trends/links').get_json()[0]
    assert link['url'] == 'https://news.example.test/b' and link['type'] == 'link'


def test_the_admin_trends(world):
    _post(world, world.author, world.pie, url='https://news.example.test/c')
    tags = _call(world, '/api/v1/admin/trends/tags', method='get').get_json()
    assert tags[0]['trendable'] is True and tags[0]['requires_review'] is False
    assert 'dmauthor' in {status['account']['acct'] for status in
                          _call(world, '/api/v1/admin/trends/statuses', method='get').get_json()}
    assert _call(world, '/api/v1/admin/trends/links', method='get').get_json()[0]['url'] == \
        'https://news.example.test/c'
    assert _call(world, '/api/v1/admin/trends/links/publishers', method='get').get_json() == []
    for path in ('tags/1/approve', 'statuses/1/reject', 'links/1/approve', 'links/publishers/1/reject'):
        assert _call(world, f'/api/v1/admin/trends/{path}').status_code == 422


def test_a_keys_own_field_comes_in_a_form_and_keys_must_be_a_list(world):
    _post(world, world.author, world.pie)
    response = world.client.post('/api/v1/admin/measures', data={
        'keys[]': 'tag_uses', 'tag_uses[id]': str(world.pie.id), 'start_at': _today(), 'end_at': _today()},
        headers={'Authorization': f'Bearer {world.token}'})
    assert response.get_json()[0]['total'] == '1'
    assert _call(world, '/api/v1/admin/measures', _window(keys='new_users')).get_json() == []
    assert _call(world, '/api/v1/admin/dimensions', _window(keys=['instance_accounts'],
                                                            instance_accounts={'domain': 'none.example.test'})
                 ).get_json() == []


def test_an_ignored_report_is_stamped_when_it_closed(world):
    from app.shared.report import ignore_report
    report = Report(reasons='Spam', type=REPORT_TYPE_USER, reporter_id=world.fan.id, suspect_user_id=world.author.id,
                    status=REPORT_STATE_NEW, updated=utcnow() - timedelta(days=3))
    db.session.add(report)
    db.session.commit()
    ignore_report(report, world.staffer)
    assert db.session.get(Report, report.id).updated.date() == utcnow().date()
