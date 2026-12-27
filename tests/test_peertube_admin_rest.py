"""More of PeerTube's administration: the server's watched words and automatic tags, the comments list with its tags,
the blocklist subscriptions, and the read-only jobs, logs, audit logs and custom config. The plugin list is always
empty. Also the web page for watched words, the federation page's list of subscriptions, and the table's migration.
"""
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from app import db
from app.constants import POST_TYPE_VIDEO
from app.models import ActivityPubLog, BannedInstances, DefederationSubscription, ModLog, Role, RolePermission, \
    SiteDomain, WatchedWordList, utcnow
from app.oauth_server import admin_scopes, tokens
from app.shared import admin as shared_admin
from app.shared import watched_words
from app.shared.media import with_media
from app.utils import set_setting
from app.storefront import clear_domain_cache
from tests.factories import grant_role, limit_role, make_admin, make_community, make_post, make_post_reply, \
    make_user
from tests.schema_history import load_revision
from tests.test_per_domain_html_routes import Visitor
from tests.two_domains import FIRST

SCOPES = 'read write admin:read admin:write'


def _role(name, *permissions):
    role = Role(name=name)
    role.permissions = [RolePermission(permission=permission) for permission in permissions]
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def world(app, api_baseline):
    """A staffer whose role covers all of these pages, a member with no role, and tokens with the admin scopes."""
    staff = _role('Staff', 'manage blocklists', 'remove and restore content', 'change instance settings',
                  'view modlog')
    set_setting(admin_scopes.SETTING, staff.id)
    registered, _secret = tokens.register_app('PeerTube admin', ['https://app.example/cb'], SCOPES, None)
    staffer = make_user(None, 'prstaff', local=True)
    grant_role(staffer, staff)
    member = make_user(None, 'prmember', local=True)
    db.session.commit()

    def headers(person, scope=SCOPES):
        return {'Authorization': f'Bearer {tokens.issue_token(registered, person, scope)[0]}'}

    return SimpleNamespace(flask=app, staffer=staffer, member=member, headers=headers, admin=headers(staffer),
                           nobody=headers(member), client=app.test_client())


def _call(world, method, path, headers=None, **kwargs):
    return getattr(world.client, method)(path, headers=headers or world.admin, **kwargs)


def _logged_in(app, user):
    return Visitor(app, user, FIRST)


@pytest.mark.parametrize('raw, normal', [
    ('Spam', 'spam'), ('  Two   Words ', 'two words'), ('ＳＰＡＭ', 'spam'), ('Straße', 'strasse'), ('', None),
    ('   ', None), (None, None), (5, None), ('x' * 101, None), ('x' * 100, 'x' * 100)])
def test_a_word_has_one_normal_form(raw, normal):
    assert watched_words.normalised_word(raw) == normal


def test_content_is_tagged_by_whole_words_and_links(world):
    watched_words.create_list(world.staffer, 'Scams', ['crypto', 'Free Money', 'c++'])
    watched_words.create_list(world.staffer, 'Rude', ['darn'])
    tag = watched_words.automatic_tags
    assert tag('Get FREE   money now') == ['Scams']
    assert tag('cryptography is fine') == []   # a whole word, not a part of one
    assert tag('I like C++ a lot', 'darn it') == ['Rude', 'Scams']   # by list name
    assert tag('see https://example.test/x') == ['external-link']
    assert tag(None, 5) == []
    assert tag('ＣＲＹＰＴＯ') == ['Scams']


@pytest.mark.parametrize('name, words, conflict', [
    ('', ['a'], False), ('x' * 101, ['a'], False), (5, ['a'], False), ('ok', [], False), ('ok', 'a', False),
    ('ok', ['a'] * 501, False), ('ok', [''], False), ('ok', [5], False), ('external-link', ['a'], True)])
def test_a_list_is_refused_when_it_cannot_be_kept(world, name, words, conflict):
    with pytest.raises(watched_words.WordsRefused) as refused:
        watched_words.create_list(world.staffer, name, words)
    assert refused.value.conflict is conflict
    assert WatchedWordList.query.count() == 0


def test_a_list_name_is_unique_and_the_lists_are_capped(world, monkeypatch):
    row = watched_words.create_list(world.staffer, 'One', ['b', 'a', 'A'])
    assert row.words == ['a', 'b']
    with pytest.raises(watched_words.WordsRefused):
        watched_words.create_list(world.staffer, 'One', ['c'])
    other = watched_words.create_list(world.staffer, 'Two', ['c'])
    with pytest.raises(watched_words.WordsRefused):
        watched_words.update_list(other, 'One', None)
    watched_words.update_list(other, None, ['d'])
    assert other.list_name == 'Two' and other.words == ['d']
    monkeypatch.setattr(watched_words, 'MAX_LISTS', 2)
    with pytest.raises(watched_words.WordsRefused):
        watched_words.create_list(world.staffer, 'Three', ['e'])


@pytest.mark.parametrize('list_id', [None, 'x', 0, 2 ** 31, 999])
def test_an_id_naming_no_list_finds_none(world, list_id):
    assert watched_words.find_list(list_id) is None


def test_peertube_keeps_the_servers_lists(world):
    made = _call(world, 'post', '/api/v1/watched-words/server/lists', json={'listName': 'Scams', 'words': ['Crypto']})
    assert made.status_code == 200, made.get_data(as_text=True)
    list_id = made.get_json()['watchedWordsList']['id']
    [listed] = _call(world, 'get', '/api/v1/watched-words/server/lists').get_json()['data']
    assert listed['listName'] == 'Scams' and listed['words'] == ['crypto'] and listed['subscriptionUrl'] is None
    assert _call(world, 'post', '/api/v1/watched-words/server/lists',
                 json={'listName': 'Scams', 'words': ['x']}).status_code == 409
    assert _call(world, 'post', '/api/v1/watched-words/server/lists', json={'listName': 'Bad'}).status_code == 400
    assert _call(world, 'put', f'/api/v1/watched-words/server/lists/{list_id}',
                 json={'words': ['bitcoin']}).status_code == 204
    assert db.session.get(WatchedWordList, list_id).words == ['bitcoin']
    assert _call(world, 'put', f'/api/v1/watched-words/server/lists/{list_id}', json={'words': []}).status_code == 400
    available = _call(world, 'get', '/api/v1/automatic-tags/server/available').get_json()
    assert available == {'available': [{'name': 'external-link', 'type': 'core'},
                                       {'name': 'Scams', 'type': 'watched-words-list'}]}
    assert _call(world, 'delete', f'/api/v1/watched-words/server/lists/{list_id}').status_code == 204
    for method in ('put', 'delete'):
        assert _call(world, method, f'/api/v1/watched-words/server/lists/{list_id}', json={}).status_code == 404


def test_no_tag_blocks_a_video(world):
    assert _call(world, 'get', '/api/v1/automatic-tags/policies/server/videos').get_json() == {'autoBlock': []}
    assert _call(world, 'put', '/api/v1/automatic-tags/policies/server/videos',
                 json={'autoBlock': ['external-link']}).status_code == 403


@pytest.mark.parametrize('method, path', [
    ('get', '/api/v1/watched-words/server/lists'), ('post', '/api/v1/watched-words/server/lists'),
    ('put', '/api/v1/watched-words/server/lists/1'), ('delete', '/api/v1/watched-words/server/lists/1'),
    ('get', '/api/v1/automatic-tags/server/available'), ('get', '/api/v1/automatic-tags/policies/server/videos'),
    ('put', '/api/v1/automatic-tags/policies/server/videos'), ('get', '/api/v1/videos/comments'),
    ('get', '/api/v1/server/blocklist/subscriptions'), ('post', '/api/v1/server/blocklist/subscriptions'),
    ('delete', '/api/v1/server/blocklist/subscriptions/1'), ('get', '/api/v1/jobs/completed'),
    ('get', '/api/v1/server/logs'), ('get', '/api/v1/server/audit-logs'), ('get', '/api/v1/config/custom')])
def test_each_needs_the_admin_scopes_and_the_pages_permission(world, method, path):
    assert _call(world, method, path, headers=world.nobody, json={}).status_code == 403
    assert getattr(world.client, method)(path, json={}).status_code == 401


def _video(community, author, title='A video'):
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/pr{uuid.uuid4().hex[:8]}', title=title)
    post.type = POST_TYPE_VIDEO
    post.url = f'https://test.piefed.local/static/media/posts/ab/cd/abcd{uuid.uuid4().hex[:11]}.mp4'
    with_media(post, status='ready', uuid=str(uuid.uuid4()), mime='video/mp4', bytes=1, duration_s=3, width=640,
               height=360, fps=30, codec='h264')
    return post


def test_the_comments_list_tags_and_filters(world):
    community = make_community('prplace')
    author = make_user(None, 'prauthor', local=True)
    video = _video(community, author, 'Searchvideo')
    article = make_post(community, author, ap_id='https://test.piefed.local/post/prart', title='x')
    watched_words.create_list(world.staffer, 'Scams', ['crypto'])
    scam = make_post_reply(video, author, body='buy crypto')
    link = make_post_reply(video, author, body='see https://example.test')
    plain = make_post_reply(video, author, body='nice video')
    make_post_reply(article, author, body='crypto on an article')
    db.session.commit()
    everything = _call(world, 'get', '/api/v1/videos/comments').get_json()
    assert everything['total'] == 3
    tags = {row['id']: row['automaticTags'] for row in everything['data']}
    assert tags == {scam.id: ['Scams'], link.id: ['external-link'], plain.id: []}
    tagged = _call(world, 'get', '/api/v1/videos/comments?autoTagOneOf=Scams&autoTagOneOf=external-link').get_json()
    assert {row['id'] for row in tagged['data']} == {scam.id, link.id} and tagged['total'] == 2
    window = _call(world, 'get', '/api/v1/videos/comments?autoTagOneOf=Scams&start=1').get_json()
    assert window == {'total': 1, 'data': []}
    for query, expected in (('search=nice', {plain.id}), ('searchAccount=prauth', {scam.id, link.id, plain.id}),
                            ('searchAccount=nobody', set()), ('searchVideo=searchvid', {scam.id, link.id, plain.id}),
                            (f'videoId={video.id}', {scam.id, link.id, plain.id}), ('videoId=junk', set()),
                            (f'videoChannelId={community.id}', {scam.id, link.id, plain.id}),
                            ('videoChannelId=x', set()), ('isLocal=false', set()),
                            ('onLocalVideo=true', {scam.id, link.id, plain.id})):
        found = _call(world, 'get', f'/api/v1/videos/comments?{query}').get_json()['data']
        assert {row['id'] for row in found} == expected, query


def test_the_owners_comment_list_carries_the_tags_too(world):
    community = make_community('prowned')
    video = _video(community, world.member)
    make_post_reply(video, world.member, body='https://example.test')
    db.session.commit()
    [row] = _call(world, 'get', '/api/v1/users/me/videos/comments', headers=world.headers(world.member, 'read')
                  ).get_json()['data']
    assert row['automaticTags'] == ['external-link']


def test_the_web_page_adds_edits_and_deletes_lists(world):
    client = _logged_in(world.flask, world.staffer)
    assert client.get('/admin/watched_words').status_code == 200
    client.post('/admin/watched_words', data={'list_name': 'Scams', 'words': 'Crypto\n\nfree money\n'})
    row = WatchedWordList.query.one()
    assert row.words == ['crypto', 'free money']
    page = client.get('/admin/watched_words').get_data(as_text=True)
    assert 'Scams' in page and 'free money' in page and 'external-link' in page
    client.post('/admin/watched_words', data={'list_name': 'Scams', 'words': 'x'})
    assert WatchedWordList.query.count() == 1
    client.post(f'/admin/watched_words/{row.id}', data={'list_name': 'Renamed', 'words': 'a'})
    assert row.list_name == 'Renamed' and row.words == ['a']
    client.post(f'/admin/watched_words/{row.id}', data={'list_name': 'Renamed', 'words': ''})
    assert row.words == ['a']   # refused: a list needs a word
    client.post(f'/admin/watched_words/{row.id}', data={'delete': '1'})
    assert WatchedWordList.query.count() == 0
    assert client.post('/admin/watched_words/999', data={}).status_code == 404


def test_the_web_page_needs_the_permission(world):
    client = _logged_in(world.flask, world.member)
    assert client.get('/admin/watched_words').status_code == 302


@pytest.mark.parametrize('raw, domain', [
    ('lists.example.test', 'lists.example.test'), ('https://Lists.Example.TEST/api/x', 'lists.example.test'),
    ('ftp://lists.example.test', None), ('https://', None), ('http://[::1', None), ('https://lists.example.test:8443/x', 'lists.example.test'), ('', None), (None, None),
    ('two words', None)])
def test_a_subscription_names_one_server(raw, domain):
    assert shared_admin.subscription_domain(raw) == domain


def test_peertube_subscribes_lists_and_unsubscribes(world):
    with patch('app.shared.admin.download_defeds') as download:
        made = _call(world, 'post', '/api/v1/server/blocklist/subscriptions',
                     json={'url': 'https://lists.example.test/blocked.json'})
    assert made.status_code == 200, made.get_data(as_text=True)
    row = DefederationSubscription.query.one()
    assert row.domain == 'lists.example.test' and download.call_args.args == (row.id, 'lists.example.test')
    assert made.get_json()['mutedServersCount'] == 0 and made.get_json()['lastSyncAt'] is None
    assert ModLog.query.filter_by(action='edit_settings').count() == 1
    db.session.add(BannedInstances(domain='bad.example.test', subscription_id=row.id, created_at=utcnow()))
    db.session.commit()
    listed = _call(world, 'get', '/api/v1/server/blocklist/subscriptions').get_json()
    assert listed['total'] == 1 and listed['data'][0]['mutedServersCount'] == 1 and listed['data'][0]['lastSyncAt']
    assert _call(world, 'get', '/api/v1/server/blocklist/subscriptions?search=nothing').get_json()['total'] == 0
    assert _call(world, 'get', '/api/v1/server/blocklist/subscriptions?sort=-createdAt').get_json()['total'] == 1
    assert _call(world, 'post', '/api/v1/server/blocklist/subscriptions',
                 json={'url': 'lists.example.test'}).status_code == 409
    assert _call(world, 'post', '/api/v1/server/blocklist/subscriptions', json={'url': 'ftp://x'}).status_code == 400
    assert _call(world, 'post', '/api/v1/server/blocklist/subscriptions',
                 json={'url': 'test.piefed.local'}).status_code == 400
    assert _call(world, 'delete', f'/api/v1/server/blocklist/subscriptions/{row.id}').status_code == 204
    assert DefederationSubscription.query.count() == 0 and BannedInstances.query.count() == 0
    assert _call(world, 'delete', f'/api/v1/server/blocklist/subscriptions/{row.id}').status_code == 404
    assert _call(world, 'delete', f'/api/v1/server/blocklist/subscriptions/{2 ** 31}').status_code == 404


def test_the_federation_page_names_a_line_that_is_no_server(world):
    rows = [DefederationSubscription(domain='Old.Example.Test'), DefederationSubscription(domain='old.example.test'),
            DefederationSubscription(domain='gone.example.test')]
    db.session.add_all(rows)
    db.session.commit()
    db.session.add(BannedInstances(domain='was.example.test', subscription_id=rows[2].id))
    db.session.commit()
    with patch('app.shared.admin.download_defeds') as download:
        refused = shared_admin.sync_defederation_subscriptions(
            'old.example.test\nnew.example.test\nnot a server\nnew.example.test\n')
    assert refused == ['not a server']
    assert sorted(row.domain for row in DefederationSubscription.query) == ['new.example.test', 'old.example.test']
    assert BannedInstances.query.count() == 0
    assert sorted(call.args[1] for call in download.call_args_list) == ['new.example.test', 'old.example.test']


def test_jobs_are_the_activities_pages_outgoing_deliveries(world):
    now = utcnow()
    db.session.add_all([
        ActivityPubLog(direction='out', activity_id='https://test.piefed.local/a/1', activity_type='Create',
                       result='success', created_at=now - timedelta(minutes=2), activity_json='{"secret": 1}'),
        ActivityPubLog(direction='out', activity_id='https://test.piefed.local/a/2', activity_type='Like',
                       result='failure', exception_message='refused', created_at=now - timedelta(minutes=1)),
        ActivityPubLog(direction='in', activity_id='https://far.example.test/a/3', activity_type='Follow',
                       result='success', created_at=now)])
    db.session.commit()
    done = _call(world, 'get', '/api/v1/jobs/completed').get_json()
    assert done['total'] == 1 and done['data'][0]['state'] == 'completed' and 'secret' not in str(done)
    assert done['data'][0]['error'] is None and done['data'][0]['canCancel'] is False
    failed = _call(world, 'get', '/api/v1/jobs/failed').get_json()
    assert failed['data'][0]['error'] == {'message': 'refused'}
    for state in ('active', 'waiting', 'delayed'):
        assert _call(world, 'get', f'/api/v1/jobs/{state}').get_json()['total'] == 0
    assert _call(world, 'get', '/api/v1/jobs/completed?jobType=video-transcoding').get_json()['total'] == 0
    oldest = _call(world, 'get', '/api/v1/jobs/failed?sort=createdAt').get_json()
    assert oldest['total'] == 1
    assert _call(world, 'get', '/api/v1/jobs/unknown').status_code == 404
    logs = _call(world, 'get', '/api/v1/server/logs').get_json()
    assert [entry['level'] for entry in logs] == ['info', 'error', 'info']
    assert logs[1]['message'] == 'refused' and logs[0]['message'] == 'out Create: success'
    errors = _call(world, 'get', '/api/v1/server/logs?level=error').get_json()
    assert [entry['activityType'] for entry in errors] == ['Like']
    later = (now + timedelta(hours=1)).isoformat() + 'Z'
    assert _call(world, 'get', f'/api/v1/server/logs?startDate={later}').get_json() == []
    earlier = (now - timedelta(seconds=90)).isoformat()
    assert len(_call(world, 'get', f'/api/v1/server/logs?endDate={earlier}').get_json()) == 1
    assert _call(world, 'get', '/api/v1/server/logs?startDate=junk').status_code == 400


def test_audit_logs_are_the_modlogs_admin_entries(world):
    db.session.add_all([ModLog(user_id=world.staffer.id, type='admin', action='edit_settings', reason='changed',
                               created_at=utcnow()),
                        ModLog(user_id=None, type='admin', action='made_up', created_at=utcnow()),
                        ModLog(user_id=world.staffer.id, type='mod', action='delete_post', created_at=utcnow())])
    db.session.commit()
    entries = _call(world, 'get', '/api/v1/server/audit-logs').get_json()
    assert [(entry['action'], entry['user']) for entry in entries] == [('edit_settings', 'prstaff'),
                                                                        ('made_up', None)]
    assert entries[0]['message'] == 'Changed settings: changed' and entries[1]['message'] == 'made_up'
    tomorrow = (utcnow() + timedelta(days=1)).isoformat()
    assert _call(world, 'get', f'/api/v1/server/audit-logs?startDate={tomorrow}').get_json() == []
    assert len(_call(world, 'get', f'/api/v1/server/audit-logs?endDate={tomorrow}').get_json()) == 2


def test_custom_config_is_read_only(world):
    config = _call(world, 'get', '/api/v1/config/custom')
    assert config.status_code == 200, config.get_data(as_text=True)
    body = config.get_json()
    assert body['instance']['name'] and 'enabled' in body['signup'] and body['contactForm'] == {'enabled': False}
    assert _call(world, 'put', '/api/v1/config/custom', json={}).status_code == 403


def test_no_plugin_is_installed(world):
    for path in ('/api/v1/plugins', '/api/v1/plugins/available'):
        assert _call(world, 'get', path).get_json() == {'total': 0, 'data': []}
    for path in ('/api/v1/plugins/peertube-plugin-x', '/api/v1/plugins/peertube-plugin-x/registered-settings'):
        assert _call(world, 'get', path).status_code == 404
    assert _call(world, 'post', '/api/v1/plugins/install', json={}).status_code == 403


def test_the_migration_adds_and_drops_the_table(world):
    migration = load_revision('d4b9e1f7a2c3_watched_word_list.py')
    watched_words.create_list(world.staffer, 'Kept', ['a'])
    db.session.commit()
    db.session.close()
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'watched_word_list' not in inspect(connection).get_table_names()
            migration.upgrade()
            assert 'watched_word_list' in inspect(connection).get_table_names()
        connection.commit()
    assert WatchedWordList.query.count() == 0


SCOPED_REFUSED = [
    ('get', '/api/v1/watched-words/server/lists'), ('post', '/api/v1/watched-words/server/lists'),
    ('put', '/api/v1/watched-words/server/lists/{list_id}'), ('delete', '/api/v1/watched-words/server/lists/{list_id}'),
    ('get', '/api/v1/automatic-tags/server/available'), ('get', '/api/v1/automatic-tags/policies/server/videos'),
    ('put', '/api/v1/automatic-tags/policies/server/videos'), ('get', '/api/v1/jobs/completed'),
    ('get', '/api/v1/jobs/failed'), ('get', '/api/v1/server/logs'), ('get', '/api/v1/config/custom'),
    ('get', '/api/v1/server/blocklist/subscriptions'), ('post', '/api/v1/server/blocklist/subscriptions'),
    ('delete', '/api/v1/server/blocklist/subscriptions/{subscription_id}')]


@pytest.fixture
def scoped(world):
    """An admin whose grant covers one domain only, and rows of the instance-wide lists, which that grant must not
    reach.
    """
    elsewhere = SiteDomain(domain='x.scoped.example.test', scheme='https', federates=True)
    db.session.add(elsewhere)
    db.session.commit()
    clear_domain_cache()
    role = limit_role(_role('XOnly', 'manage blocklists', 'remove and restore content', 'change instance settings',
                            'view modlog'), elsewhere)
    set_setting(admin_scopes.SETTING, role.id)
    holder = make_user(None, 'prscoped', local=True)
    holder.site_domain_id = elsewhere.id
    db.session.commit()
    grant_role(holder, role)
    listed = watched_words.create_list(world.staffer, 'Kept', ['a'])
    subscription = DefederationSubscription(domain='lists.example.test')
    db.session.add(subscription)
    db.session.add(ActivityPubLog(direction='out', activity_id='https://test.piefed.local/a/1', activity_type='Like',
                                  result='success', created_at=utcnow()))
    db.session.commit()
    return SimpleNamespace(headers=world.headers(holder), list_id=listed.id, subscription_id=subscription.id)


@pytest.mark.parametrize('method, path', SCOPED_REFUSED)
def test_a_domain_scoped_admin_is_refused_the_instance_wide_lists(world, scoped, method, path):
    path = path.format(list_id=scoped.list_id, subscription_id=scoped.subscription_id)
    with patch('app.shared.admin.download_defeds'):
        response = _call(world, method, path, headers=scoped.headers,
                         json={'listName': 'New', 'words': ['b'], 'url': 'other.example.test', 'autoBlock': []})
    assert response.status_code == 403, (method, path, response.get_data(as_text=True))
    assert WatchedWordList.query.count() == 1 and DefederationSubscription.query.count() == 1
