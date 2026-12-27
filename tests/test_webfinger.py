"""WebFinger, /.well-known/webfinger (RFC 7033): who may ask, how the resource is read, which local accounts,
communities and feeds it names, and what the answer says.
"""
import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.models import utcnow
from tests.factories import make_community, make_feed, make_local_feed, make_site, make_user, seed_community_owner


def webfinger_get(app, resource=None, user_agent=None):
    """GET /.well-known/webfinger through the real route, so that the allowlist and ban guards run and an abort() gives
    the status a peer sees.

    `user_agent` sets the requesting domain: requestor_domain() takes it from the User-Agent's `+URL` comment.
    """
    headers = {}
    if user_agent is not None:
        headers['User-Agent'] = user_agent
    query = f'?resource={resource}' if resource is not None else ''
    with app.test_client() as client:
        return client.get(f'/.well-known/webfinger{query}', headers=headers)


def seed_local_actors(host='peer.example'):
    """A Site row, which every request reads, and the instance and local user with id 1 that `make_community` refers
    to. The user is named 'communityowner'.
    """
    site = make_site()
    instance = seed_community_owner(host)
    db.session.commit()
    return site, instance


def test_a_request_with_no_requesting_domain_skips_both_guards(app, db_session, monkeypatch):
    """Without a `+URL` comment in the User-Agent there is no domain to check. Both guards refuse everything here, so a
    403 would show that one ran.
    """
    seed_local_actors()
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: True)
    monkeypatch.setattr(activitypub_routes, 'instance_allowed', lambda domain: False)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='plain-agent-without-a-url')

    assert response.status_code != 403


def test_a_banned_requesting_domain_is_refused(app, db_session, monkeypatch):
    """Allowlist mode is off, so `instance_banned` decides."""
    site, instance = seed_local_actors()
    site.allowlist_mode = 0
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: False)
    seen = {}

    def fake_banned(domain):
        seen['domain'] = domain
        return True

    monkeypatch.setattr(activitypub_routes, 'instance_banned', fake_banned)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://blocked.example)')

    assert response.status_code == 403
    assert seen['domain'] == 'blocked.example'


def test_an_unbanned_requesting_domain_is_served(app, db_session, monkeypatch):
    site, instance = seed_local_actors()
    site.allowlist_mode = 0
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: False)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: False)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://friendly.example)')

    assert response.status_code != 403


def test_allowlist_intense_refuses_a_domain_not_on_the_list(app, db_session, monkeypatch):
    """`use_allowlist` and the mode ALLOWLIST_INTENSE (2) together ask `instance_allowed`. `instance_banned` permits
    here, so only the allowlist can refuse.
    """
    site, instance = seed_local_actors()
    site.allowlist_mode = 2
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: True)
    monkeypatch.setattr(activitypub_routes, 'instance_allowed', lambda domain: False)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: False)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://stranger.example)')

    assert response.status_code == 403


def test_allowlist_intense_serves_a_domain_on_the_list(app, db_session, monkeypatch):
    """`instance_banned` refuses here, so only the allowlist can permit."""
    site, instance = seed_local_actors()
    site.allowlist_mode = 2
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: True)
    monkeypatch.setattr(activitypub_routes, 'instance_allowed', lambda domain: True)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: True)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://allowed.example)')

    assert response.status_code != 403


def test_allowlist_mode_below_intense_falls_through_to_the_ban_check(app, db_session, monkeypatch):
    """`use_allowlist` is on but the mode is 1 (strong). `instance_allowed` refuses here and `instance_banned` permits,
    so being served shows which one decided.
    """
    site, instance = seed_local_actors()
    site.allowlist_mode = 1
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: True)
    monkeypatch.setattr(activitypub_routes, 'instance_allowed', lambda domain: False)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: False)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://strongmode.example)')

    assert response.status_code != 403


def test_use_allowlist_off_falls_through_to_the_ban_check_even_at_intense_mode(app, db_session, monkeypatch):
    """The other condition alone: the mode is 2 (intense) but `use_allowlist` is off. `instance_allowed` refuses here,
    so being served shows it was not asked.
    """
    site, instance = seed_local_actors()
    site.allowlist_mode = 2
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: False)
    monkeypatch.setattr(activitypub_routes, 'instance_allowed', lambda domain: False)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: False)

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://offmode.example)')

    assert response.status_code != 403


def test_a_request_without_a_resource_argument_is_400(app, db_session):
    """RFC 7033 4.2: an absent `resource` parameter must be a 400. No User-Agent is sent, so the access guards are
    skipped.
    """
    seed_local_actors()

    response = webfinger_get(app)

    assert response.status_code == 400


def test_an_acct_resource_resolves_a_local_user(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='acct:alice@test.piefed.local')

    assert response.status_code == 200
    assert response.content_type == 'application/jrd+json'
    assert response.json['subject'] == 'acct:alice@test.piefed.local'


def test_a_url_resource_resolves_by_its_last_path_segment(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='https://test.piefed.local/u/alice')

    assert response.status_code == 200
    assert response.json['subject'] == 'acct:alice@test.piefed.local'


def test_a_url_resource_containing_acct_is_still_parsed_as_a_url(app, db_session):
    """Only a resource that starts with 'acct:' is an acct resource. Read as a URL, this one only ends in alice's name,
    so it is the 404 of any URL that is not alice's own (RFC 7033 4.4.1).
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='https://test.piefed.local/acct:x/alice')

    assert response.status_code == 404


@pytest.mark.parametrize('resource', ['https://test.piefed.local/c/alice', 'https://test.piefed.local/alice',
                                      'https://test.piefed.local/u/bob/alice', 'https://test.piefed.local/f/alice'])
def test_a_url_that_only_ends_in_a_name_is_404(app, db_session, resource):
    """The resource must identify the entity: its public URL or its actor id, not any URL whose last segment is the
    name (RFC 7033 4.4.1).
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    assert webfinger_get(app, resource=resource).status_code == 404


@pytest.mark.parametrize('resource', ['https://TEST.piefed.local/u/Alice', 'http://test.piefed.local/u/alice'])
def test_an_entitys_own_url_is_read_with_case_and_scheme_ignored(app, db_session, resource):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource=resource)

    assert response.status_code == 200
    assert response.json['subject'] == 'acct:alice@test.piefed.local'


def test_a_community_and_a_feed_resolve_by_their_own_urls(app, db_session):
    seed_local_actors()
    make_community('goldart')
    make_local_feed('news', public=True)

    assert webfinger_get(app, resource='https://test.piefed.local/c/goldart').json['subject'] == \
        'acct:goldart@test.piefed.local'
    assert webfinger_get(app, resource='https://test.piefed.local/f/news').json['subject'] == \
        'acct:news@test.piefed.local'


def test_a_plain_http_url_resource_also_resolves(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='http://test.piefed.local/u/alice')

    assert response.status_code == 200
    assert response.content_type == 'application/jrd+json'
    assert response.json['subject'] == 'acct:alice@test.piefed.local'


def test_a_malformed_resource_is_400(app, db_session):
    """A resource with no scheme is malformed, which RFC 7033 makes a 400. A well-formed one that names nobody here is
    a 404.

    Only the status is asserted: flask_smorest's handler writes the body and leaves out the description given to
    abort().
    """
    seed_local_actors()

    response = webfinger_get(app, resource='alice-with-no-scheme')

    assert response.status_code == 400


@pytest.mark.parametrize('resource', ['mailto:abc@def.com', 'foo://piefed.test', 'xmpp:alice@test.piefed.local'])
def test_a_well_formed_resource_of_another_scheme_is_404(app, db_session, resource):
    """RFC 7033 4.5: a resource may use any URI scheme. One this server does not know is well formed but names nothing
    it holds, so it is a 404 and not a 400.
    """
    seed_local_actors()

    response = webfinger_get(app, resource=resource)

    assert response.status_code == 404


@pytest.mark.parametrize('resource', ['https://[x', 'https://test.piefed.local:abc/u/alice', 'https://%zz/u/alice'])
def test_a_url_resource_whose_host_cannot_be_read_is_404(app, db_session, resource):
    """furl raises ValueError on an unterminated IPv6 bracket, a port that is not a number or a host it does not
    accept, and the requester writes the resource. It must not become a 500: such a URL names no host, so it is not
    ours.
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    with app.test_client() as client:
        response = client.get('/.well-known/webfinger', query_string={'resource': resource})

    assert response.status_code == 404


def test_the_instance_actor_is_served_from_the_special_case(app, db_session):
    """The instance's own name is answered before any lookup. No account, community or feed here has that name, so a
    lookup would end in a 404.
    """
    seed_local_actors()

    response = webfinger_get(app, resource='acct:test.piefed.local@test.piefed.local')

    assert response.status_code == 200
    assert response.content_type == 'application/jrd+json'
    assert response.json['subject'] == 'acct:test.piefed.local@test.piefed.local'
    assert response.json['aliases'] == ['https://test.piefed.local/actor']
    assert response.headers['Cache-Control'] == 'public, max-age=15'
    assert response.headers['Access-Control-Allow-Origin'] == '*'


def test_the_instance_actor_links_name_the_profile_page_and_the_actor(app, db_session):
    """Remote software finds a link by its `rel`."""
    seed_local_actors()

    response = webfinger_get(app, resource='acct:test.piefed.local@test.piefed.local')

    assert response.status_code == 200
    rels = {link['rel']: link for link in response.json['links']}
    assert rels['http://webfinger.net/rel/profile-page']['type'] == 'text/html'
    assert rels['http://webfinger.net/rel/profile-page']['href'] == 'https://test.piefed.local/about'
    assert rels['self']['type'] == 'application/activity+json'
    assert rels['self']['href'] == 'https://test.piefed.local/actor'


def test_a_user_is_matched_case_insensitively(app, db_session):
    """The subject names the account as stored, not as asked (RFC 7033 4.4.1). A peer compares it with
    `preferredUsername@host`, and another case would look like another account.
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='acct:ALICE@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Person'
    assert response.json['subject'] == 'acct:alice@test.piefed.local'


def test_the_subject_keeps_a_stored_names_capitals(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'Alice', local=True)

    assert webfinger_get(app, resource='acct:alice@test.piefed.local').json['subject'] == \
        'acct:Alice@test.piefed.local'


@pytest.mark.parametrize('resource', ['acct:GOLDART@test.piefed.local', 'acct:~NEWS@test.piefed.local'])
def test_a_community_or_feed_subject_is_its_stored_name(app, db_session, resource):
    seed_local_actors()
    make_community('goldart')
    make_local_feed('news', public=True)

    subject = webfinger_get(app, resource=resource).json['subject']

    assert subject == f"acct:{resource.split(':')[1].split('@')[0].lstrip('~').lower()}@test.piefed.local"


def test_an_acct_resource_naming_another_port_is_404(app, db_session, monkeypatch):
    """Another port is another server."""
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'test.piefed.local:8443')
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    with app.test_client() as client:
        response = client.get('/.well-known/webfinger?resource=acct:alice@test.piefed.local:9999')

    assert response.status_code == 404


def test_an_acct_resource_on_a_server_name_with_a_port_resolves(app, db_session, monkeypatch):
    """This app's own lookups of a server with a port send `acct:alice@host:8443`, as Mastodon's do. The subject keeps
    the port.
    """
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'test.piefed.local:8443')
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    with app.test_client() as client:
        response = client.get('/.well-known/webfinger?resource=acct:alice@test.piefed.local:8443')

    assert response.status_code == 200
    assert response.json['subject'] == 'acct:alice@test.piefed.local:8443'


@pytest.mark.parametrize('resource, status', [(None, 400), ('acct:nobody@test.piefed.local', 404),
                                              ('acct:alice@test.piefed.local', 200),
                                              ('acct:goldart@test.piefed.local', 200),
                                              ('acct:~news@test.piefed.local', 200)])
def test_every_answer_allows_any_origin(app, db_session, resource, status):
    """RFC 7033 5: a WebFinger server must send Access-Control-Allow-Origin, so that a browser can read the answer, a
    4xx included. The app-wide after_request hook sets it too (CORS_ALLOW_ORIGIN, default `*`), and it must not appear
    twice.
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)
    make_community('goldart')
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource=resource)

    assert response.status_code == status
    assert response.headers.getlist('Access-Control-Allow-Origin') == ['*']


def test_a_refused_requester_is_told_so_with_any_origin_allowed(app, db_session, monkeypatch):
    seed_local_actors()
    monkeypatch.setattr(activitypub_routes, 'get_setting', lambda name, default=None: False)
    monkeypatch.setattr(activitypub_routes, 'instance_banned', lambda domain: True)

    response = webfinger_get(app, resource='acct:alice@test.piefed.local',
                             user_agent='Mastodon/4.2 (+https://blocked.example)')

    assert response.status_code == 403
    assert response.headers.getlist('Access-Control-Allow-Origin') == ['*']


def test_a_user_is_not_matched_by_alt_user_name(app, db_session):
    """`alt_user_name` is the private-voting pseudonym: resolving it would name the account behind it."""
    site, instance = seed_local_actors()
    user = make_user(instance, 'alice', local=True)
    user.alt_user_name = 'alice_alt'
    db.session.commit()

    response = webfinger_get(app, resource='acct:alice_alt@test.piefed.local')

    assert response.status_code == 404


def test_a_deleted_user_is_not_served(app, db_session):
    site, instance = seed_local_actors()
    user = make_user(instance, 'alice', local=True)
    user.deleted = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:alice@test.piefed.local')

    assert response.status_code == 404


def test_a_banned_user_is_not_served(app, db_session):
    site, instance = seed_local_actors()
    user = make_user(instance, 'alice', local=True)
    user.banned = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:alice@test.piefed.local')

    assert response.status_code == 404


def test_a_remote_user_is_not_served(app, db_session):
    """An instance must not answer for an actor it does not host. `make_user` makes a remote user unless given
    local=True.
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice')

    response = webfinger_get(app, resource='acct:alice@test.piefed.local')

    assert response.status_code == 404


def test_a_user_response_carries_the_fep_3b86_create_template(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='acct:alice@test.piefed.local')

    assert response.status_code == 200
    rels = {link['rel'] for link in response.json['links']}
    assert 'https://w3id.org/fep/3b86/Create' in rels


def test_a_community_is_served_when_no_user_matches(app, db_session):
    seed_local_actors()
    make_community(name='books', host='test.piefed.local')

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Group'


def test_a_local_only_community_is_not_served(app, db_session):
    seed_local_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.local_only = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 404


def test_a_banned_community_is_not_served(app, db_session):
    """Deleting a community bans it to hide it, so without this a deleted community would stay resolvable."""
    seed_local_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.banned = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 404


def test_a_deleted_community_is_not_served(app, db_session):
    """`ap_deleted_at` alone hides it: `banned` stays False here."""
    seed_local_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.ap_deleted_at = utcnow()
    db.session.commit()

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 404


def test_a_remote_community_is_not_served(app, db_session):
    """A community copied from another host carries that host's `ap_id`, so it is never a local name."""
    seed_local_actors()
    community = make_community(name='books', host='peer.example')
    community.ap_id = 'books@peer.example'
    db.session.commit()

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 404


def test_a_community_with_a_non_null_ap_id_is_not_served(app, db_session):
    """Only `ap_id` marks it as remote here: its URL is on this instance's own host."""
    seed_local_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.ap_id = 'books@test.piefed.local'
    db.session.commit()

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 404


def test_a_community_response_carries_the_fep_3b86_follow_template(app, db_session):
    seed_local_actors()
    make_community(name='books', host='test.piefed.local')

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 200
    rels = {link['rel'] for link in response.json['links']}
    assert 'https://w3id.org/fep/3b86/Follow' in rels
    assert 'https://w3id.org/fep/3b86/Create' not in rels


def test_a_feed_is_served_when_no_user_or_community_matches(app, db_session):
    """The last lookup of the chain. It needs `make_local_feed`, since a `make_feed` row has an `ap_id`."""
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_tilde_resource_resolves_a_feed_directly(app, db_session):
    """A leading `~` asks for a feed only. A user holds the same name here, and would be found first without it."""
    site, instance = seed_local_actors()
    make_user(instance, 'news', local=True)
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:~news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_private_feed_is_not_served(app, db_session):
    """A feed its owner has not published must not have its existence and URL told to any instance that asks."""
    seed_local_actors()
    make_local_feed('secret', public=False)

    response = webfinger_get(app, resource='acct:secret@test.piefed.local')

    assert response.status_code == 404


def test_a_remote_feed_is_not_served(app, db_session):
    """The feed is public, not banned and not deleted, so only its `ap_id` can hide it."""
    site, instance = seed_local_actors()
    make_feed(instance, name='news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 404


def test_a_feed_response_carries_neither_fep_3b86_template(app, db_session):
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    rels = {link['rel'] for link in response.json['links']}
    assert 'https://w3id.org/fep/3b86/Create' not in rels
    assert 'https://w3id.org/fep/3b86/Follow' not in rels


def test_a_banned_feed_is_not_served(app, db_session):
    """The feed stays public, so only the ban can hide it."""
    seed_local_actors()
    feed = make_local_feed('news', public=True)
    feed.banned = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 404


def test_a_deleted_feed_is_not_served(app, db_session):
    """A Feed has no `deleted` column: `ap_deleted_at` marks it as deleted. The feed stays public and not banned, so
    nothing else can hide it.
    """
    seed_local_actors()
    feed = make_local_feed('news', public=True)
    feed.ap_deleted_at = utcnow()
    db.session.commit()

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 404


@pytest.mark.parametrize('resource', ['acct:NEWS@test.piefed.local', 'acct:~NEWS@test.piefed.local'])
def test_a_feed_name_lookup_is_case_insensitive(app, db_session, resource):
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource=resource)

    assert response.status_code == 200


def test_a_tilde_resource_for_a_nonexistent_feed_is_404(app, db_session):
    seed_local_actors()

    response = webfinger_get(app, resource='acct:~ghost@test.piefed.local')

    assert response.status_code == 404


def test_a_tilde_resource_bypasses_the_community_lookup_too(app, db_session):
    """A community holds the same name here, and would be found first without the `~`."""
    seed_local_actors()
    make_community(name='news', host='test.piefed.local')
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:~news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_community_with_the_same_name_precedes_a_feed_in_the_non_tilde_chain(app, db_session):
    seed_local_actors()
    make_community(name='books', host='test.piefed.local')
    make_local_feed('books', public=True)

    response = webfinger_get(app, resource='acct:books@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Group'


def test_a_deleted_user_with_the_same_name_falls_through_to_the_feed(app, db_session):
    site, instance = seed_local_actors()
    user = make_user(instance, 'news', local=True)
    user.deleted = True
    db.session.commit()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_banned_user_with_the_same_name_falls_through_to_the_feed(app, db_session):
    site, instance = seed_local_actors()
    user = make_user(instance, 'news', local=True)
    user.banned = True
    db.session.commit()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_remote_user_with_the_same_name_falls_through_to_the_feed(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'news')
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_local_only_community_with_the_same_name_falls_through_to_the_feed(app, db_session):
    seed_local_actors()
    community = make_community(name='news', host='test.piefed.local')
    community.local_only = True
    db.session.commit()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_tilde_prefix_is_not_recognized_in_url_form(app, db_session):
    """Only an acct resource may carry the `~`. In a URL it is part of the name, which matches nothing although a feed
    'news' exists.
    """
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='https://test.piefed.local/f/~news')

    assert response.status_code == 404


def test_a_feed_alias_and_self_link_use_the_feed_public_url(app, db_session):
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:news@test.piefed.local')

    assert response.status_code == 200
    expected_url = 'https://test.piefed.local/f/news'
    assert response.json['aliases'] == [expected_url]
    assert response.json['links'][0]['href'] == expected_url
    assert response.json['links'][1]['href'] == expected_url


def test_a_feed_actor_with_surrounding_whitespace_is_matched_after_stripping(app, db_session):
    """`%20` is decoded to a space before the resource is split, so it ends up in the name."""
    seed_local_actors()
    make_local_feed('news', public=True)

    response = webfinger_get(app, resource='acct:%20news@test.piefed.local')

    assert response.status_code == 200
    assert response.json['links'][1]['properties'][
        'https://www.w3.org/ns/activitystreams#type'] == 'Feed'


def test_a_tilde_resource_does_not_resolve_a_remote_feed(app, db_session):
    """As test_a_remote_feed_is_not_served, through the `~` form."""
    site, instance = seed_local_actors()
    make_feed(instance, name='news', public=True)

    response = webfinger_get(app, resource='acct:~news@test.piefed.local')

    assert response.status_code == 404


def test_a_tilde_resource_for_a_private_feed_is_not_served(app, db_session):
    """As test_a_private_feed_is_not_served, through the `~` form."""
    seed_local_actors()
    make_local_feed('secret', public=False)

    response = webfinger_get(app, resource='acct:~secret@test.piefed.local')

    assert response.status_code == 404


def test_a_tilde_resource_for_a_banned_feed_is_not_served(app, db_session):
    """As test_a_banned_feed_is_not_served, through the `~` form."""
    seed_local_actors()
    feed = make_local_feed('news', public=True)
    feed.banned = True
    db.session.commit()

    response = webfinger_get(app, resource='acct:~news@test.piefed.local')

    assert response.status_code == 404


def test_a_tilde_resource_for_a_deleted_feed_is_not_served(app, db_session):
    """As test_a_deleted_feed_is_not_served, through the `~` form."""
    seed_local_actors()
    feed = make_local_feed('news', public=True)
    feed.ap_deleted_at = utcnow()
    db.session.commit()

    response = webfinger_get(app, resource='acct:~news@test.piefed.local')

    assert response.status_code == 404


def test_an_unknown_actor_is_404(app, db_session):
    """RFC 7033 wants a 404, so that a peer reading only the status can tell an unknown actor from a found one."""
    seed_local_actors()

    response = webfinger_get(app, resource='acct:nobody@test.piefed.local')

    assert response.status_code == 404


def test_a_query_for_another_domain_is_404(app, db_session):
    """RFC 7033 has a server answer only for resources it is authoritative for. A local alice exists, and must not be
    given as the answer about another domain's alice.
    """
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='acct:alice@evil.example')

    assert response.status_code == 404


def test_a_url_resource_on_another_domain_is_404(app, db_session):
    """The host of a URL is held to the same rule as the domain of an acct resource."""
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='https://evil.example/u/alice')

    assert response.status_code == 404


def test_the_domain_comparison_is_case_insensitive(app, db_session):
    site, instance = seed_local_actors()
    make_user(instance, 'alice', local=True)

    response = webfinger_get(app, resource='acct:alice@TEST.PieFed.local')

    assert response.status_code == 200
    assert response.json['subject'] == 'acct:alice@test.piefed.local'
