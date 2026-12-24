"""What this instance tells the rest of the fediverse about itself.

Sub-project 106 -- the metadata routes in `app/activitypub/routes.py`:
`.well-known/nodeinfo`, `host-meta`, both nodeinfo documents, Mastodon's
`/api/v1/instance` and `/api/v1/instance/domain_blocks`, Lemmy's
`/api/v3/site` and `/api/v3/federated_instances`, and the two
unauthenticated POST endpoints that answer whether an IP or an email address
is banned here.

Those last two are what another instance calls to share a blocklist, so they
are open to anyone and rate-limited rather than authenticated.

One defect: both of them read `request.form.get(...).split(',')`, and `.get`
answers None when the field is absent -- an `AttributeError`, which is a 500
from a POST anybody can make (D1298).

Every route here is `@cache.cached`, so each test clears the cache first:
without that the second test in a class reads the first one's body (fact 633).
"""
import pytest
from flask import current_app, g

from app import cache, db
from app.models import (AllowedInstances, BannedInstances, Instance, IpBan,
                        Site, User)
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.name = 'Probeland'
    g.site.registration_mode = 'Open'
    db.session.commit()
    cache.clear()
    return SimpleNamespace(app=app, client=app.test_client(),
                           baseline=api_baseline)


class TestWhereToLookForThings:
    def test_the_nodeinfo_index_names_both_schemas(self, env):
        links = env.client.get('/.well-known/nodeinfo').get_json()['links']
        rels = {link['rel'] for link in links}
        assert 'http://nodeinfo.diaspora.software/ns/schema/2.0' in rels
        assert 'http://nodeinfo.diaspora.software/ns/schema/2.1' in rels

    def test_and_where_each_one_is(self, env):
        links = env.client.get('/.well-known/nodeinfo').get_json()['links']
        for link in links:
            assert link['href'].startswith(current_app.config['SERVER_URL'])

    def test_host_meta_points_at_webfinger(self, env):
        response = env.client.get('/.well-known/host-meta')
        assert response.status_code == 200
        assert response.content_type.startswith('application/xrd+xml')
        assert b'/.well-known/webfinger?resource={uri}' in response.data

    @pytest.mark.parametrize('path', ['/nodeinfo/2.0', '/nodeinfo/2.0.json'])
    def test_the_two_point_oh_document(self, env, path):
        cache.clear()
        document = env.client.get(path).get_json()
        assert document['version'] == '2.0'
        assert document['software']['name'] == 'piefed'

    @pytest.mark.parametrize('path', ['/nodeinfo/2.1', '/nodeinfo/2.1.json'])
    def test_the_two_point_one_document(self, env, path):
        cache.clear()
        document = env.client.get(path).get_json()
        assert document['version'] == '2.1'
        assert document['software']['name'] == 'piefed'
        assert 'repository' in document['software']


class TestWhatMastodonAsksFor:
    def test_the_instance_describes_itself(self, env):
        document = env.client.get('/api/v1/instance').get_json()
        assert document['title'] == 'Probeland'
        assert document['uri'] == current_app.config['SERVER_NAME']
        assert document['stats']['user_count'] >= 1

    def test_an_open_instance_says_registrations_are_open(self, env):
        g.site.registration_mode = 'Open'
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v1/instance').get_json()
        assert document['registrations'] is True
        assert document['approval_required'] is False

    def test_a_closed_one_says_they_are_not(self, env):
        g.site.registration_mode = 'Closed'
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v1/instance').get_json()
        assert document['registrations'] is False

    def test_one_that_reads_applications_says_so(self, env):
        g.site.registration_mode = 'RequireApplication'
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v1/instance').get_json()
        assert document['registrations'] is True
        assert document['approval_required'] is True

    def test_the_domains_this_instance_refuses(self, env):
        db.session.add(BannedInstances(domain='nasty.test', reason='spam'))
        db.session.commit()
        cache.clear()
        blocks = env.client.get('/api/v1/instance/domain_blocks').get_json()
        entry = next(block for block in blocks
                     if block['domain'] == 'nasty.test')
        assert entry['severity'] == 'suspend'
        assert entry['comment'] == 'spam'
        assert entry['digest']

    def test_a_ban_with_no_reason_given(self, env):
        db.session.add(BannedInstances(domain='nasty.test'))
        db.session.commit()
        cache.clear()
        blocks = env.client.get('/api/v1/instance/domain_blocks').get_json()
        entry = next(block for block in blocks
                     if block['domain'] == 'nasty.test')
        assert entry['comment'] == ''

    def test_an_instance_on_an_allowlist_publishes_no_blocklist(self, env):
        """With an allowlist the blocklist says nothing about who is allowed,
        so publishing it would be misleading."""
        from app.utils import set_setting
        db.session.add(BannedInstances(domain='nasty.test'))
        db.session.commit()
        set_setting('use_allowlist', True)
        cache.clear()
        assert env.client.get('/api/v1/instance/domain_blocks').get_json() == []


class TestWhatLemmyAsksFor:
    def test_the_site_document(self, env):
        response = env.client.get('/api/v3/site')
        assert response.status_code == 200
        assert 'site_view' in response.get_json()

    def test_the_instances_this_one_knows(self, env):
        remote = env.baseline.instance_remote
        remote.software = 'lemmy'
        remote.version = '0.19.5'
        remote.gone_forever = False
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v3/federated_instances').get_json()
        linked = document['federated_instances']['linked']
        entry = next(row for row in linked if row['domain'] == remote.domain)
        assert entry['software'] == 'lemmy'
        assert entry['version'] == '0.19.5'

    def test_an_instance_with_no_software_recorded(self, env):
        remote = env.baseline.instance_remote
        remote.software = ''
        remote.version = ''
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v3/federated_instances').get_json()
        entry = next(row for row in
                     document['federated_instances']['linked']
                     if row['domain'] == remote.domain)
        assert 'software' not in entry
        assert 'version' not in entry

    def test_this_instance_is_not_in_its_own_list(self, env):
        document = env.client.get('/api/v3/federated_instances').get_json()
        domains = {row['domain'] for row in
                   document['federated_instances']['linked']}
        assert current_app.config['SERVER_NAME'] not in domains

    def test_one_that_is_gone_forever_is_not_listed(self, env):
        remote = env.baseline.instance_remote
        remote.gone_forever = True
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v3/federated_instances').get_json()
        domains = {row['domain'] for row in
                   document['federated_instances']['linked']}
        assert remote.domain not in domains

    def test_a_blocked_instance_is_listed_as_blocked_not_linked(self, env):
        remote = env.baseline.instance_remote
        remote.gone_forever = False
        db.session.add(BannedInstances(domain=remote.domain))
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v3/federated_instances').get_json()
        federated = document['federated_instances']
        assert remote.domain in {row['domain'] for row in federated['blocked']}
        assert remote.domain not in {row['domain']
                                     for row in federated['linked']}

    def test_an_allowed_instance_is_listed_as_allowed(self, env):
        db.session.add(AllowedInstances(domain='friend.test'))
        db.session.commit()
        cache.clear()
        document = env.client.get('/api/v3/federated_instances').get_json()
        assert 'friend.test' in {row['domain'] for row in
                                 document['federated_instances']['allowed']}


class TestAskingWhetherAnAddressIsBanned:
    @pytest.mark.parametrize('path, field', [('/api/is_ip_banned', 'ip_addresses'),
                                             ('/api/is_email_banned', 'emails')])
    def test_nobody_is_told(self, env, path, field):
        """Upstream answers anyone; whether an address is banned here is not public."""
        db.session.add(IpBan(ip_address='10.0.0.9'))
        db.session.commit()
        response = env.client.post(path, data={field: '10.0.0.9'})
        assert response.status_code == 404
        assert b'true' not in response.data
