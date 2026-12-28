"""The admin pages that scan a remote server: `admin_federation_remote_scan`, which subscribes to communities on a
Lemmy, PieFed or Mbin instance, and `admin_federation_mastodon_scan`, which follows accounts.

Both act on what the remote server says, so some tests are about an answer the code should not trust: an empty
nodeinfo, pages that never get shorter, unsupported software. The first contacts neither a banned instance nor a domain
of our own; the second follows nobody on a banned instance."""
import json
import socket
from unittest.mock import Mock, patch

import httpx
import pytest
import respx

from app import cache, db
from app.models import BannedInstances, Community, SiteDomain, User
from app.storefront import clear_domain_cache
from app.capped_fetch import PAGE_MAX_BYTES
from tests.factories import grant_permission, make_instance, make_user
from tests.test_no_http_to_hosted import _getaddrinfo_without_the_network

pytestmark = pytest.mark.usefixtures('site')

NODEINFO = {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0',
                       'href': 'https://remote.example/nodeinfo/2.0'}]}


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    assert founder.id == 1  # user 1 passes every permission check
    ordinary = make_user(instance, 'ordinary', local=True)
    ordinary.verified = True
    db.session.commit()
    return instance, ordinary


def _settings_admin(instance, name='settingsadmin'):
    """An admin holding only 'change instance settings'. Not user 1, who passes every check."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, 'change instance settings')
    return user


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A CSRF token that `client`'s session accepts."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


@pytest.fixture
def admin_client(app, db_session):
    instance, ordinary = _seed()
    admin = _settings_admin(instance)
    client = app.test_client()
    login(client, admin)
    return client, csrf(app, client)


@pytest.fixture(autouse=True)
def no_memoized_answers():
    cache.clear()
    yield
    cache.clear()


def _scan(client, token, **overrides):
    """Post the remote scan form; returns the response and the patched `flash` and `render_template`."""
    data = {'remote_url': 'https://remote.example', 'communities_requested': '25',
            'minimum_posts': '100', 'minimum_active_users': '100',
            'remote_scan_submit': 'Scan', 'csrf_token': token}
    data.update(overrides)
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        with patch('app.admin.routes.flash') as flashed:
            response = client.post('/admin/federation/remote_scan', data=data)
    return response, flashed, render


def _flashes(flashed):
    return [call.args[0] for call in flashed.call_args_list]


def _responses(*payloads):
    """A `get_request` side effect: one response per payload, in the order the route makes its requests."""
    return [Mock(status_code=200, text=json.dumps(payload)) for payload in payloads]


def _lemmy_community(actor_id, name='c', posts=1000, active=1000):
    return {'community': {'actor_id': actor_id, 'name': name},
            'counts': {'posts': posts, 'users_active_week': active}}


def _piefed_community(actor_id, name='c', posts=1000, active=1000):
    return {'community': {'actor_id': actor_id, 'name': name},
            'counts': {'post_count': posts, 'active_weekly': active}}


def _magazine(profile_id, name='m', entries=1000, subscribers=1000):
    return {'apProfileId': profile_id, 'name': name, 'entryCount': entries,
            'subscriptionsCount': subscribers}


def _software(name):
    return {'software': {'name': name}}


@pytest.mark.parametrize('path', ['/admin/federation/remote_scan',
                                  '/admin/federation/mastodon_scan'])
def test_the_scan_pages_need_the_settings_permission(app, db_session, path):
    instance, ordinary = _seed()
    client = app.test_client()
    login(client, ordinary)

    response = client.get(path)

    assert response.status_code == 302
    assert '/permission_denied' in response.headers['Location']


@pytest.mark.parametrize('url', [
    'remote.example',
    'http://remote.example',
    'https://remote.example/',
    'https://remote.example/path',
    'https://',
])
def test_a_url_that_is_not_a_bare_https_host_is_refused(admin_client, url):
    """The route appends paths to this URL as text, so anything but a bare `https://host` would send a request the admin
    did not intend."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        response, flashed, _render = _scan(client, token, remote_url=url)

    assert response.status_code == 302
    assert get_request.call_args_list == []
    assert 'does not appear to be a valid url' in ' '.join(_flashes(flashed))


def test_a_banned_instance_is_not_scanned(admin_client):
    """A wildcard ban is a pattern, so comparing the domain with the stored rows would miss it."""
    client, token = admin_client
    db.session.add(BannedInstances(domain='ev*l.example'))
    db.session.commit()
    cache.clear()

    with patch('app.admin.routes.get_request') as get_request:
        response, flashed, _render = _scan(client, token,
                                           remote_url='https://evil.example')

    assert response.status_code == 302
    assert get_request.call_args_list == [], 'a banned instance was contacted'
    assert 'is a banned instance' in ' '.join(_flashes(flashed))


@pytest.mark.parametrize('remote_url', ['https://shop.example', 'https://test.piefed.local', 'https://SHOP.example.'])
def test_one_of_our_own_domains_is_not_scanned(admin_client, remote_url):
    """Nothing is fetched from a domain this server hosts: the scan is refused with a message before any request."""
    client, token = admin_client
    db.session.add(SiteDomain(domain='shop.example'))
    db.session.commit()
    clear_domain_cache()

    with patch('app.admin.routes.get_request') as get_request:
        response, flashed, _render = _scan(client, token, remote_url=remote_url)
    clear_domain_cache()

    assert response.status_code == 302
    assert get_request.call_args_list == [], 'one of our own domains was contacted'
    assert 'is one of this server' in ' '.join(_flashes(flashed))


@pytest.mark.parametrize('rel', ['http://nodeinfo.diaspora.software/ns/schema/2.0',
                                 'http://nodeinfo.diaspora.software/ns/schema/2.1'])
def test_a_nodeinfo_pointing_at_one_of_our_domains_is_refused_not_a_500(admin_client, monkeypatch, rel):
    """The hosted-fetch guard answers such a link with an empty 421, which is not JSON. The real get_request runs here
    and only the remote server is mocked."""
    client, token = admin_client
    db.session.add(SiteDomain(domain='shop.example'))
    db.session.commit()
    clear_domain_cache()
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)
    with respx.mock(assert_all_called=False) as router:
        router.get('https://remote.example/.well-known/nodeinfo').respond(
            200, json={'links': [{'rel': rel, 'href': 'https://shop.example/nodeinfo/2.0'}]})
        shop = router.get(host='shop.example').respond(200, json=_software('lemmy'))
        response, flashed, _render = _scan(client, token)
    clear_domain_cache()

    assert response.status_code == 302
    assert shop.call_count == 0, 'one of our own domains was contacted'
    assert 'did not answer with a nodeinfo document' in ' '.join(_flashes(flashed))


@pytest.mark.parametrize('first, second', [
    (Mock(status_code=200, text='<html>not json</html>'), None),
    (Mock(status_code=404, text=''), None),
    (Mock(status_code=200, text='[1, 2]'), None),
    (Mock(status_code=200, text=json.dumps({'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0',
                                                      'href': 'https://remote.example/nodeinfo/2.0'}]})),
     Mock(status_code=200, text='<html>not json</html>')),
    (Mock(status_code=200, text=json.dumps({'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0',
                                                      'href': 'https://remote.example/nodeinfo/2.0'}]})),
     Mock(status_code=500, text=json.dumps(_software('lemmy')))),
])
def test_a_nodeinfo_answer_that_is_no_json_document_is_a_message_not_a_500(admin_client, first, second):
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = [first] if second is None else [first, second]
        response, flashed, _render = _scan(client, token)

    assert response.status_code == 302
    assert 'did not answer with a nodeinfo document' in ' '.join(_flashes(flashed))


def test_a_plainly_banned_instance_is_not_scanned(admin_client):
    """The control for the wildcard test above."""
    client, token = admin_client
    db.session.add(BannedInstances(domain='evil.example'))
    db.session.commit()
    cache.clear()

    with patch('app.admin.routes.get_request') as get_request:
        _response, flashed, _render = _scan(client, token,
                                            remote_url='https://evil.example')

    assert get_request.call_args_list == []
    assert 'is a banned instance' in ' '.join(_flashes(flashed))


def test_a_nodeinfo_without_a_supported_schema_link_is_not_a_500(admin_client):
    """The remote server chooses this document, so any server could otherwise hand the admin a 500."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses({'links': []})
        response, flashed, _render = _scan(client, token)

    assert response.status_code == 302
    assert 'did not advertise a nodeinfo 2.0 or 2.1 document' in \
        ' '.join(_flashes(flashed))


@pytest.mark.parametrize('nodeinfo', [
    {}, {'links': None}, {'links': {'rel': 'x'}}, {'links': ['x', {}]},
    {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0'}]},
    {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.0', 'href': 5}]},
])
def test_an_incomplete_nodeinfo_is_a_message_not_a_500(admin_client, nodeinfo):
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(nodeinfo)
        response, flashed, _render = _scan(client, token)

    assert response.status_code == 302
    assert 'did not advertise a nodeinfo 2.0 or 2.1 document' in ' '.join(_flashes(flashed))


@pytest.mark.parametrize('document', [{}, {'software': None}, {'software': 'lemmy'}, {'software': {'version': '1'}}])
def test_a_nodeinfo_that_names_no_software_is_refused_not_a_500(admin_client, document):
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, document)
        response, flashed, _render = _scan(client, token)

    assert response.status_code == 302
    assert 'does not appear to be a lemmy, mbin, or piefed instance' in ' '.join(_flashes(flashed))


def test_a_nodeinfo_advertising_schema_2_1_is_accepted(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(
            {'links': [{'rel': 'http://nodeinfo.diaspora.software/ns/schema/2.1',
                        'href': 'https://remote.example/nodeinfo/2.1'}]},
            _software('lemmy'),
            {'communities': []})
        response, flashed, _render = _scan(client, token, dry_run='y')

    assert response.status_code == 302
    assert get_request.call_args_list[1].args == ('https://remote.example/nodeinfo/2.1',)


@pytest.mark.parametrize('software', ['mastodon', 'peertube', 'wordpress'])
def test_an_unsupported_software_is_refused(admin_client, software):
    """The scan speaks only the Lemmy, PieFed and Mbin APIs."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software(software))
        response, flashed, _render = _scan(client, token)

    assert response.status_code == 302
    assert '/admin/federation' in response.headers['Location']
    assert 'does not appear to be a lemmy, mbin, or piefed instance' in \
        ' '.join(_flashes(flashed))


@pytest.mark.parametrize('software, endpoint, page_key, full_page', [
    ('lemmy', '/api/v3/community/list', 'communities',
     [_lemmy_community(f'https://remote.example/c/{i}') for i in range(50)]),
    ('piefed', '/api/alpha/community/list', 'communities',
     [_piefed_community(f'https://remote.example/c/{i}') for i in range(50)]),
    ('mbin', '/api/magazines', 'items',
     [_magazine(f'https://remote.example/m/{i}') for i in range(50)]),
])
def test_a_server_that_never_returns_a_short_page_does_not_loop_forever(
        admin_client, software, endpoint, page_key, full_page):
    """A loop ends on a short page, and the remote server decides how long each page is. Without a cap, one that always
    answers a full page would hold a worker forever and grow the list without bound."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = ([Mock(status_code=200, text=json.dumps(NODEINFO)),
                                    Mock(status_code=200, text=json.dumps(_software(software)))]
                                   + [Mock(status_code=200, text=json.dumps({page_key: full_page}))] * 400)
        response, flashed, _render = _scan(client, token, dry_run='y')

    assert response.status_code == 302
    paged = [call for call in get_request.call_args_list
             if endpoint in str(call.args[0])]
    assert len(paged) == 200
    assert [call.kwargs['params']['p' if software == 'mbin' else 'page']
            for call in paged][-1] == '200'


@pytest.mark.parametrize('software, page_key, builder, dry_label', [
    ('lemmy', 'communities', _lemmy_community, 'Local Communities on the server'),
    ('piefed', 'communities', _piefed_community, 'Local Communities on the server'),
    ('mbin', 'items', _magazine, 'Local Magazines on the server'),
])
def test_a_dry_run_reports_the_counts_without_subscribing(
        admin_client, software, page_key, builder, dry_label):
    client, token = admin_client
    page = [builder('https://remote.example/c/good'),
            builder('https://remote.example/c/quiet', posts=1)
            if software != 'mbin' else _magazine('https://remote.example/m/q',
                                                 entries=1)]

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software(software),
                                             {page_key: page})
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _response, flashed, _render = _scan(client, token, dry_run='y')

    message = ' '.join(_flashes(flashed))
    assert dry_label in message
    assert subscribe.delay.call_args_list == []
    # A page of 50 communities with long descriptions can pass get_request's default 1 MiB.
    assert get_request.call_args_list[2].kwargs == {'params': get_request.call_args_list[2].kwargs['params'],
                                                    'max_bytes': PAGE_MAX_BYTES}


@pytest.mark.parametrize('software, page_key, builder', [
    ('lemmy', 'communities', _lemmy_community),
    ('piefed', 'communities', _piefed_community),
    ('mbin', 'items', _magazine),
])
def test_a_community_already_known_is_not_scanned_again(
        admin_client, software, page_key, builder):
    """The remote actor id is `actor_id` for the two Lemmy-family APIs and `apProfileId` for Mbin."""
    client, token = admin_client
    db.session.add(Community(name='known', title='known',
                             ap_public_url='https://remote.example/c/known'))
    db.session.commit()

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(
            NODEINFO, _software(software),
            {page_key: [builder('https://remote.example/c/known')]})
        with patch('app.admin.routes.do_subscribe') as subscribe:
            _scan(client, token)

    assert subscribe.delay.call_args_list == []


@pytest.mark.parametrize('software, page_key, low, ok', [
    ('lemmy', 'communities',
     _lemmy_community('https://remote.example/c/low', posts=99),
     _lemmy_community('https://remote.example/c/ok', posts=100)),
    ('piefed', 'communities',
     _piefed_community('https://remote.example/c/low', posts=99),
     _piefed_community('https://remote.example/c/ok', posts=100)),
    ('mbin', 'items',
     _magazine('https://remote.example/m/low', entries=99),
     _magazine('https://remote.example/m/ok', entries=100)),
])
def test_the_minimum_post_count_is_strict(admin_client, software, page_key,
                                          low, ok):
    """The admin types the minimum, so a community exactly on it is included."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software(software),
                                             {page_key: [low, ok]})
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = Mock(ap_id='found')
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token, minimum_posts='100')

    assert subscribe.delay.call_count == 1


@pytest.mark.parametrize('software, page_key, low, ok', [
    ('lemmy', 'communities',
     _lemmy_community('https://remote.example/c/low', active=99),
     _lemmy_community('https://remote.example/c/ok', active=100)),
    ('piefed', 'communities',
     _piefed_community('https://remote.example/c/low', active=99),
     _piefed_community('https://remote.example/c/ok', active=100)),
    ('mbin', 'items',
     _magazine('https://remote.example/m/low', subscribers=99),
     _magazine('https://remote.example/m/ok', subscribers=100)),
])
def test_the_minimum_user_count_is_strict(admin_client, software, page_key,
                                          low, ok):
    """Mbin reports no weekly actives, so its branch compares the subscriber count."""
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software(software),
                                             {page_key: [low, ok]})
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = Mock(ap_id='found')
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token, minimum_active_users='100')

    assert subscribe.delay.call_count == 1


@pytest.mark.parametrize('software, page_key, builder', [
    ('lemmy', 'communities', _lemmy_community),
    ('piefed', 'communities', _piefed_community),
    ('mbin', 'items', _magazine),
])
def test_a_community_whose_name_is_a_bad_word_is_excluded(
        admin_client, software, page_key, builder):
    client, token = admin_client

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(
            NODEINFO, _software(software),
            {page_key: [builder('https://remote.example/c/bad', name='bad')]})
        with patch('app.admin.routes.is_bad_name', return_value=True):
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token)

    assert subscribe.delay.call_args_list == []


@pytest.mark.parametrize('software, page_key, builder', [
    ('lemmy', 'communities', _lemmy_community),
    ('piefed', 'communities', _piefed_community),
    ('mbin', 'items', _magazine),
])
def test_asking_for_fewer_than_are_available_takes_that_many(
        admin_client, software, page_key, builder):
    client, token = admin_client
    page = [builder(f'https://remote.example/c/{i}') for i in range(5)]

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software(software),
                                             {page_key: page})
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = Mock(ap_id='found')
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token, communities_requested='2')

    assert subscribe.delay.call_count == 2


def test_asking_for_more_than_are_available_takes_all_of_them(admin_client):
    client, token = admin_client
    page = [_lemmy_community(f'https://remote.example/c/{i}') for i in range(3)]

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software('lemmy'),
                                             {'communities': page})
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = Mock(ap_id='found')
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token, communities_requested='500')

    assert subscribe.delay.call_count == 3


def test_a_community_that_cannot_be_found_is_skipped(admin_client):
    """search_for_community reaches the remote instance, so a candidate that passed every filter can still be
    unreachable."""
    client, token = admin_client
    page = [_lemmy_community('https://remote.example/c/gone'),
            _lemmy_community('https://remote.example/c/here')]

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software('lemmy'),
                                             {'communities': page})
        with patch('app.admin.routes.search_for_community') as search:
            search.side_effect = [None, Mock(ap_id='here')]
            with patch('app.admin.routes.do_subscribe') as subscribe:
                _scan(client, token)

    assert subscribe.delay.call_count == 1
    assert subscribe.delay.call_args.args == ('here', 1)
    assert subscribe.delay.call_args.kwargs == {'admin_preload': True}


def test_the_scan_runs_inline_and_reports_results_in_debug(app, admin_client):
    """A debug run subscribes synchronously and flashes each result, so an operator can see why one failed."""
    client, token = admin_client
    page = [_lemmy_community('https://remote.example/c/x')]

    with patch('app.admin.routes.get_request') as get_request:
        get_request.side_effect = _responses(NODEINFO, _software('lemmy'),
                                             {'communities': page})
        with patch('app.admin.routes.search_for_community') as search:
            search.return_value = Mock(ap_id='found')
            with patch('app.admin.routes.do_subscribe',
                       return_value='subscribed ok') as subscribe:
                with patch.dict(app.config, {'DEBUG': True}):
                    _response, flashed, _render = _scan(client, token)

    assert subscribe.call_args.args == ('found', 1)
    assert any('subscribed ok' in message for message in _flashes(flashed))


def test_the_remote_scan_page_renders_without_a_submission(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/federation/remote_scan')

    assert response.status_code == 200
    assert render.call_args.args == ('admin/federation_remote_scan.html',)


def _mastodon(client, token, **overrides):
    """Post the Mastodon scan form; returns the response and the patched `flash` and `render_template`."""
    data = {'mastodon_url': 'https://mastodon.example', 'accounts_requested': '25',
            'minimum_statuses': '50', 'minimum_followers': '10',
            'mastodon_scan_submit': 'Scan', 'csrf_token': token}
    data.update(overrides)
    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        with patch('app.admin.routes.flash') as flashed:
            response = client.post('/admin/federation/mastodon_scan', data=data)
    return response, flashed, render


def test_a_banned_mastodon_instance_is_not_scanned(admin_client):
    """`bulk_follow` fetches each actor and creates local rows for it, so following accounts on a defederated instance
    is federating with it."""
    client, token = admin_client
    db.session.add(BannedInstances(domain='mastodon.example'))
    db.session.commit()
    cache.clear()

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon'):
        with patch('app.admin.routes.fetch_mastodon_directory') as directory:
            with patch('app.admin.routes.bulk_follow') as follow:
                response, flashed, _render = _mastodon(client, token)

    assert response.status_code == 302
    assert directory.call_args_list == [], 'a banned instance was contacted'
    assert follow.delay.call_args_list == []
    assert 'is a banned instance' in ' '.join(_flashes(flashed))


def test_a_server_whose_nodeinfo_cannot_be_read_is_refused(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.remote_instance_software',
               side_effect=OSError('connection refused')):
        response, flashed, _render = _mastodon(client, token)

    assert response.status_code == 302
    assert 'Could not read nodeinfo' in ' '.join(_flashes(flashed))


def test_a_server_that_is_not_mastodon_is_refused(admin_client):
    """Only Mastodon and its close forks have `/api/v1/directory`, so this turns a later 404 into a clear message."""
    client, token = admin_client

    with patch('app.admin.routes.remote_instance_software', return_value='lemmy'):
        with patch('app.admin.routes.fetch_mastodon_directory') as directory:
            response, flashed, _render = _mastodon(client, token)

    assert response.status_code == 302
    assert directory.call_args_list == []
    assert 'reports its software as' in ' '.join(_flashes(flashed))


def test_a_mastodon_dry_run_reports_the_counts_without_following(admin_client):
    client, token = admin_client
    stats = {'seen': 10, 'bots': 2, 'below_minimum_statuses': 3,
             'below_minimum_followers': 1, 'candidates': 4}

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon'):
        with patch('app.admin.routes.fetch_mastodon_directory', return_value=[]):
            with patch('app.admin.routes.directory_candidates',
                       return_value=(['a@mastodon.example'], stats)):
                with patch('app.admin.routes.bulk_follow') as follow:
                    _response, flashed, _render = _mastodon(client, token,
                                                            mastodon_dry_run='y')

    assert 'Dry run for' in ' '.join(_flashes(flashed))
    assert follow.delay.call_args_list == []


def test_a_mastodon_scan_matching_nothing_says_so(admin_client):
    client, token = admin_client
    stats = {'seen': 10, 'bots': 10, 'below_minimum_statuses': 0,
             'below_minimum_followers': 0, 'candidates': 0}

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon'):
        with patch('app.admin.routes.fetch_mastodon_directory', return_value=[]):
            with patch('app.admin.routes.directory_candidates',
                       return_value=([], stats)):
                with patch('app.admin.routes.bulk_follow') as follow:
                    _response, flashed, _render = _mastodon(client, token)

    assert 'matched those filters' in ' '.join(_flashes(flashed))
    assert follow.delay.call_args_list == []


def test_a_mastodon_scan_queues_the_follows_as_user_one(admin_client):
    """Queued as user 1, as the community scans do: follows made as another user could not be undone by the admin."""
    client, token = admin_client
    handles = ['a@mastodon.example', 'b@mastodon.example']
    stats = {'seen': 2, 'bots': 0, 'below_minimum_statuses': 0,
             'below_minimum_followers': 0, 'candidates': 2}

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon'):
        with patch('app.admin.routes.fetch_mastodon_directory',
                   return_value=['account']) as directory:
            with patch('app.admin.routes.directory_candidates',
                       return_value=(handles, stats)) as candidates:
                with patch('app.admin.routes.bulk_follow') as follow:
                    _response, flashed, _render = _mastodon(
                        client, token, minimum_statuses='7',
                        minimum_followers='3', accounts_requested='9',
                        exclude_bots='y')

    assert directory.call_args.args == ('https://mastodon.example',)
    assert candidates.call_args.args == (['account'], 'mastodon.example')
    assert candidates.call_args.kwargs == {'minimum_statuses': 7,
                                           'minimum_followers': 3,
                                           'exclude_bots': True, 'limit': 9}
    assert follow.delay.call_args.args == (1, handles)
    assert 'Following 2 accounts' in ' '.join(_flashes(flashed))


def test_a_mastodon_scan_runs_inline_in_debug(app, admin_client):
    client, token = admin_client
    stats = {'seen': 1, 'bots': 0, 'below_minimum_statuses': 0,
             'below_minimum_followers': 0, 'candidates': 1}

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon'):
        with patch('app.admin.routes.fetch_mastodon_directory', return_value=[]):
            with patch('app.admin.routes.directory_candidates',
                       return_value=(['a@mastodon.example'], stats)):
                with patch('app.admin.routes.bulk_follow') as follow:
                    with patch.dict(app.config, {'DEBUG': True}):
                        _mastodon(client, token)

    assert follow.call_args.args == (1, ['a@mastodon.example'])
    assert follow.delay.call_args_list == []


def test_a_trailing_slash_on_the_mastodon_url_is_stripped(admin_client):
    """The URL is joined to API paths as text, so a slash left on it would double."""
    client, token = admin_client

    with patch('app.admin.routes.remote_instance_software',
               return_value='mastodon') as software:
        with patch('app.admin.routes.fetch_mastodon_directory',
                   return_value=[]) as directory:
            with patch('app.admin.routes.directory_candidates',
                       return_value=([], {})):
                _mastodon(client, token,
                          mastodon_url='  https://mastodon.example/  ')

    assert software.call_args.args == ('https://mastodon.example',)
    assert directory.call_args.args == ('https://mastodon.example',)


def test_the_mastodon_scan_page_renders_without_a_submission(admin_client):
    client, token = admin_client

    with patch('app.admin.routes.render_template', return_value='rendered') as render:
        response = client.get('/admin/federation/mastodon_scan')

    assert response.status_code == 200
    assert render.call_args.args == ('admin/federation_mastodon_scan.html',)


@pytest.mark.parametrize('address', ['https://mastodon.example', 'https://MASTODON.example/', 'https://mastodon.example:443/about'])
def test_a_banned_mastodon_instance_is_not_even_asked_what_it_runs(admin_client, address):
    client, token = admin_client
    db.session.add(BannedInstances(domain='mastodon.example'))
    db.session.commit()
    cache.clear()

    with patch('app.admin.routes.remote_instance_software', return_value='mastodon') as asked:
        response, flashed, _render = _mastodon(client, token, mastodon_url=address)

    assert response.status_code == 302
    assert asked.call_args_list == []
    assert 'is a banned instance' in ' '.join(_flashes(flashed))
