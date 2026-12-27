"""find_actor_or_create, its cached wrapper, and HttpSignature.signed_request.

The one remote actor these need is served by `http_mock`. conftest's NullCache makes every memoized read miss, so "the
second call is cached" would pass for the wrong reason: the caching tests take the `real_cache` fixture.
"""

import json
from urllib.parse import urlparse

import httpx
import pytest
from cachelib import SimpleCache
from flask import current_app

from app import cache, db
from app.activitypub.signature import HttpSignature, RsaKeys
from app.activitypub.util import find_actor_or_create, find_actor_or_create_cached
from app.models import Community, User, utcnow
from tests.factories import make_instance, make_user

REMOTE_DOMAIN = 'remotepeer.example.org'
REMOTE_COMMUNITY_URL = f'https://{REMOTE_DOMAIN}/c/piefed_meta'

# Shaped after docs/activitypub_examples/communities.md, on a reserved example domain. `icon` is left out, because
# actor_json_to_model would fetch the image.
REMOTE_COMMUNITY_ACTOR = {
    '@context': ['https://www.w3.org/ns/activitystreams', 'https://w3id.org/security/v1'],
    'attributedTo': f'{REMOTE_COMMUNITY_URL}/moderators',
    'endpoints': {'sharedInbox': f'https://{REMOTE_DOMAIN}/inbox'},
    'featured': f'{REMOTE_COMMUNITY_URL}/featured',
    'followers': f'{REMOTE_COMMUNITY_URL}/followers',
    'id': REMOTE_COMMUNITY_URL,
    'inbox': f'{REMOTE_COMMUNITY_URL}/inbox',
    'moderators': f'{REMOTE_COMMUNITY_URL}/moderators',
    'name': 'PieFed Meta',
    'newModsWanted': False,
    'outbox': f'{REMOTE_COMMUNITY_URL}/outbox',
    'postingRestrictedToMods': False,
    'preferredUsername': 'piefed_meta',
    'privateMods': False,
    'publicKey': {
        'id': f'{REMOTE_COMMUNITY_URL}#main-key',
        'owner': REMOTE_COMMUNITY_URL,
        'publicKeyPem': '-----BEGIN PUBLIC KEY-----\nnot-a-real-key\n-----END PUBLIC KEY-----\n',
    },
    'published': '2024-01-04T08:55:20.668181+00:00',
    'sensitive': False,
    'source': {'content': 'Discuss PieFed project direction.', 'mediaType': 'text/markdown'},
    'summary': '<p>Discuss PieFed project direction.</p>',
    'type': 'Group',
    'updated': '2024-11-12T05:01:43.466282+00:00',
    'url': REMOTE_COMMUNITY_URL,
}


@pytest.fixture
def local_instance():
    """The Instance row for this server. It must be id 1: make_user(None, ...) writes instance_id=1, a foreign key."""
    return make_instance(current_app.config['SERVER_NAME'], software='piefed')


@pytest.fixture
def remote_instance():
    """The Instance row for the peer. Without it find_instance_id inserts one and fires new_instance_profile_task, which
    runs at once under this suite's Celery settings and would fetch the peer's nodeinfo."""
    return make_instance(REMOTE_DOMAIN, software='piefed')


def make_local_actor(name):
    """A local User reachable by its own actor URL. make_user leaves ap_profile_id NULL, which find_local_user matches
    on; production fills it in."""
    user = make_user(None, name, local=True)
    user.ap_profile_id = f'https://{current_app.config["SERVER_NAME"]}/u/{name.lower()}'
    db.session.commit()
    return user


def make_remote_actor(instance, name):
    """A remote User that will not be refreshed on lookup: schedule_actor_refresh fetches any remote actor whose
    ap_fetched_at is NULL or older than a day."""
    user = make_user(instance, name)
    user.ap_fetched_at = utcnow()
    db.session.commit()
    return user


def test_find_actor_or_create(app, db_session, site, local_instance, remote_instance, http_mock):
    server_name = app.config['SERVER_NAME']
    local_user = make_local_actor('localadmin')
    remote_user = make_remote_actor(remote_instance, 'wakko')
    http_mock.get(REMOTE_COMMUNITY_URL).mock(
        return_value=httpx.Response(200, json=REMOTE_COMMUNITY_ACTOR))

    found = find_actor_or_create(f'https://{server_name}/u/localadmin', create_if_not_found=False)
    assert isinstance(found, User)
    assert found.id == local_user.id

    assert find_actor_or_create('https://notreal.example.com/u/fake', create_if_not_found=False) is None

    assert find_actor_or_create(f'https://{server_name}/c/asdfasdf',
                                community_only=True,
                                create_if_not_found=False) is None

    community = find_actor_or_create(REMOTE_COMMUNITY_URL,
                                     community_only=True,
                                     create_if_not_found=True)
    assert isinstance(community, Community)
    assert community.name == 'piefed_meta'
    assert community.title == 'PieFed Meta'
    assert community.ap_profile_id == REMOTE_COMMUNITY_URL
    assert community.instance_id == remote_instance.id
    assert db.session.query(Community).filter_by(ap_profile_id=REMOTE_COMMUNITY_URL).one().id == community.id

    assert find_actor_or_create(f'https://{server_name}/f/asdfasdf',
                                feed_only=True,
                                create_if_not_found=False) is None

    by_handle = find_actor_or_create(f'wakko@{REMOTE_DOMAIN}', create_if_not_found=True)
    assert isinstance(by_handle, User)
    assert by_handle.id == remote_user.id


def test_a_local_users_own_handle_resolves(app, db_session, site, local_instance):
    """A handle on any hosted domain is that domain's own account, looked up here and never fetched. A local user's
    ap_id is NULL, so a lookup by ap_id alone would miss it and send WebFinger to this site's own domain."""
    server_name = app.config['SERVER_NAME']
    local_user = make_local_actor('localadmin')

    assert find_actor_or_create(f'localadmin@{server_name}', create_if_not_found=False).id == local_user.id
    assert find_actor_or_create(f'nobody@{server_name}') is None
    assert find_actor_or_create(f'https://{server_name}/u/localadmin',
                                create_if_not_found=False).id == local_user.id


@pytest.fixture
def real_cache(app, monkeypatch):
    """Swap conftest's NullCache for a working one, for one test. Flask-Caching looks its backend up in
    app.extensions['cache'][cache] on every access, so replacing that entry is enough."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    return cache


def test_find_actor_or_create_cached(app, db_session, site, local_instance, remote_instance,
                                     http_mock, real_cache):
    server_name = app.config['SERVER_NAME']
    local_user = make_local_actor('localadmin')
    remote_user = make_remote_actor(remote_instance, 'wakko')
    http_mock.get(REMOTE_COMMUNITY_URL).mock(
        return_value=httpx.Response(200, json=REMOTE_COMMUNITY_ACTOR))

    # Twice: the second call is the memoized one.
    found = find_actor_or_create_cached(f'https://{server_name}/u/localadmin', create_if_not_found=False)
    assert isinstance(found, User)
    assert found.id == local_user.id
    again = find_actor_or_create_cached(f'https://{server_name}/u/localadmin', create_if_not_found=False)
    assert again is not None
    assert again.id == local_user.id

    assert find_actor_or_create_cached('https://notreal.example.com/u/fake',
                                       create_if_not_found=False) is None

    assert find_actor_or_create_cached(f'https://{server_name}/c/asdfasdf',
                                       community_only=True,
                                       create_if_not_found=False) is None

    community = find_actor_or_create_cached(REMOTE_COMMUNITY_URL,
                                            community_only=True,
                                            create_if_not_found=True)
    assert isinstance(community, Community)
    assert community.name == 'piefed_meta'
    community_id = community.id

    cached_community = find_actor_or_create_cached(REMOTE_COMMUNITY_URL,
                                                   community_only=True,
                                                   create_if_not_found=False)
    assert cached_community is not None
    assert cached_community.id == community_id

    assert find_actor_or_create_cached(f'https://{server_name}/f/asdfasdf',
                                       feed_only=True,
                                       create_if_not_found=False) is None

    by_handle = find_actor_or_create_cached(f'wakko@{REMOTE_DOMAIN}', create_if_not_found=True)
    assert isinstance(by_handle, User)
    assert by_handle.id == remote_user.id

    # A live model attached to this session, not a pickled copy: the wrapper caches an id and fetches the row again.
    assert found in db.session
    assert cached_community in db.session


def test_the_cached_wrapper_serves_a_stale_id_when_the_url_lookup_can_no_longer_find_it(
        app, db_session, site, local_instance, remote_instance, http_mock, real_cache):
    """Calling it twice cannot tell a cache hit from the database answering the same question again. So the community is
    moved away from its actor URL once the cache holds it, and only the cached (id, type) pair can still find it."""
    http_mock.get(REMOTE_COMMUNITY_URL).mock(
        return_value=httpx.Response(200, json=REMOTE_COMMUNITY_ACTOR))

    community = find_actor_or_create_cached(REMOTE_COMMUNITY_URL,
                                            community_only=True,
                                            create_if_not_found=True)
    community_id = community.id
    # This lookup fills the memoized entry: the wrapper stored what the creation returned under a key that nothing
    # reads.
    assert find_actor_or_create_cached(REMOTE_COMMUNITY_URL,
                                       community_only=True,
                                       create_if_not_found=False).id == community_id

    community.ap_profile_id = f'https://{REMOTE_DOMAIN}/c/renamed_out_of_the_way'
    db.session.commit()

    assert find_actor_or_create(REMOTE_COMMUNITY_URL,
                                community_only=True,
                                create_if_not_found=False) is None
    from_cache = find_actor_or_create_cached(REMOTE_COMMUNITY_URL,
                                             community_only=True,
                                             create_if_not_found=False)
    assert isinstance(from_cache, Community)
    assert from_cache.id == community_id


@pytest.mark.parametrize('change', ['banned', 'deleted'])
def test_the_cached_wrapper_refuses_a_remote_user_banned_or_deleted_after_caching(
        app, db_session, site, local_instance, remote_instance, real_cache, change):
    """A cache hit fetches the row by primary key, so the wrapper has to repeat the checks the uncached path makes. The
    first call is asserted, so the refusal is of a cached id and not a miss."""
    url = f'https://{REMOTE_DOMAIN}/u/wakko'
    user = make_remote_actor(remote_instance, 'wakko')
    user.ap_profile_id = url
    db.session.commit()
    assert find_actor_or_create_cached(url, create_if_not_found=False).id == user.id

    setattr(user, change, True)
    db.session.commit()

    assert find_actor_or_create_cached(url, create_if_not_found=False) is None


def test_the_cached_wrapper_refuses_a_local_user_banned_after_caching(
        app, db_session, site, local_instance, real_cache):
    """As above: a hit filters on `banned` as the uncached path's `find_local_user` does."""
    url = f'https://{app.config["SERVER_NAME"]}/u/localadmin'
    user = make_local_actor('localadmin')
    assert find_actor_or_create_cached(url, create_if_not_found=False).id == user.id

    user.banned = True
    db.session.commit()

    assert find_actor_or_create_cached(url, create_if_not_found=False) is None


def test_signed_request_async(app):
    """Test the signed_request function with send_via_async=True to verify signature generation"""
    private_key, public_key = RsaKeys.generate_keypair()

    test_body = {
        "type": "Create",
        "id": "https://example.com/activities/1",
        "actor": "https://example.com/users/testuser",
        "object": {
            "type": "Note",
            "content": "Test content"
        }
    }

    test_uri = "https://remote.example.com/inbox"
    test_key_id = "https://example.com/users/testuser#main-key"

    # Called three times: the first is a cache miss for the parsed key, the
    # other two exercise the hit path.
    for _ in range(3):
        result = HttpSignature.signed_request(
            uri=test_uri,
            body=test_body,
            private_key=private_key,
            key_id=test_key_id,
            content_type="application/activity+json",
            method="post",
            timeout=10,
            send_via_async=True
        )

    # Verify the result is a tuple of (uri, headers, body_bytes)
    assert isinstance(result, tuple)
    assert len(result) == 3

    returned_uri, headers, body_bytes = result

    # Verify the URI is returned correctly
    assert returned_uri == test_uri

    # Verify body_bytes is properly JSON-encoded
    assert isinstance(body_bytes, bytes)
    decoded_body = json.loads(body_bytes.decode('utf8'))
    assert decoded_body['type'] == 'Create'
    assert decoded_body['id'] == test_body['id']
    assert '@context' in decoded_body  # Should be added automatically

    # Verify required headers exist
    assert 'Host' in headers
    assert 'Date' in headers
    assert 'Digest' in headers
    assert 'Content-Type' in headers
    assert 'Signature' in headers
    assert 'User-Agent' in headers

    # Verify header values
    assert headers['Host'] == 'remote.example.com'
    assert headers['Content-Type'] == 'application/activity+json'
    assert headers['Digest'].startswith('SHA-256=')

    # Verify the Signature header format
    signature_header = headers['Signature']
    assert 'keyId=' in signature_header
    assert 'headers=' in signature_header
    assert 'signature=' in signature_header
    assert 'algorithm=' in signature_header
    assert test_key_id in signature_header
    assert 'rsa-sha256' in signature_header

    # Parse and verify the signature details
    signature_details = HttpSignature.parse_signature(signature_header)
    assert signature_details['keyid'] == test_key_id
    assert signature_details['algorithm'] == 'rsa-sha256'
    assert isinstance(signature_details['signature'], bytes)
    assert len(signature_details['signature']) > 0

    # Verify the required headers are included in the signature
    required_headers = ['host', 'date', 'digest', 'content-type']
    for header in required_headers:
        assert header in [h.lower() for h in signature_details['headers']]

    # Verify the digest is correct
    expected_digest = HttpSignature.calculate_digest(body_bytes)
    assert headers['Digest'] == expected_digest

    # Verify the signature can be verified with the public key.
    # Reconstruct the signed string - must include all headers in the exact order
    uri_parts = urlparse(test_uri)

    signed_string_parts = []
    for header_name in signature_details['headers']:
        if header_name == '(request-target)':
            signed_string_parts.append(f"(request-target): post {uri_parts.path}")
        elif header_name == 'host':
            signed_string_parts.append(f"host: {headers['Host']}")
        elif header_name == 'date':
            signed_string_parts.append(f"date: {headers['Date']}")
        elif header_name == 'digest':
            signed_string_parts.append(f"digest: {headers['Digest']}")
        elif header_name == 'content-type':
            signed_string_parts.append(f"content-type: {headers['Content-Type']}")

    signed_string = "\n".join(signed_string_parts)

    # verify_signature raises on a bad signature and returns None on a good one,
    # so letting it raise here is the assertion.
    HttpSignature.verify_signature(signature_details['signature'], signed_string, public_key)
