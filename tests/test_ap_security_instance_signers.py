"""Secure mode and a peer server's own actor as a signer.

A server actor (Lemmy's site actor at https://host/, Mastodon's /actor) is never stored as a User or Community. Lemmy
signs every fetch with its site actor, so unless secure mode learns those actors' keys it refuses Lemmy every post and
comment.
"""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from flask import g

from app import db
from app.activitypub import entitlement
from app.activitypub.entitlement import InstanceSigner, audience_entitles, instance_signer, server_actor_key, \
    server_actor_url
from app.activitypub.signature import HttpSignature
from app.federation_urls import MissingInstanceKey
from app.models import Instance, Site
from app.utils import set_setting
from tests.factories import a_keypair, make_banned_instance, make_instance
from tests.test_ap_content_objects import _double_the_delegates, seed_local_post, signed_ap_get

pytestmark = pytest.mark.usefixtures('redis_double')

UA = 'Lemmy/0.19.13; +https://lemmy.example'
LEMMY = 'https://lemmy.example/'
MASTODON = 'https://masto.example/actor'


def server_actor(owner, public_key, *, key_id=None, name=None, **overrides):
    """A server actor's document as Lemmy (root path) or Mastodon (/actor, preferredUsername = host) publish it."""
    document = {'id': owner, 'type': 'Application', 'preferredUsername': name or owner.split('/')[2],
                'inbox': owner.rstrip('/') + '/inbox',
                'publicKey': {'id': key_id or f'{owner}#main-key', 'owner': owner, 'publicKeyPem': public_key}}
    document.update(overrides)
    return document


@pytest.fixture
def peers(app, db_session, monkeypatch):
    """Secure mode on, a local post, two known peers and their server actors' keypairs; the outbound fetch doubled."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    lemmy_private, lemmy_public = a_keypair()
    masto_private, masto_public = a_keypair()
    lemmy = make_instance('lemmy.example', software='lemmy')
    masto = make_instance('masto.example', software='mastodon')
    documents = {LEMMY: server_actor(LEMMY, lemmy_public), MASTODON: server_actor(MASTODON, masto_public)}
    fetch = Mock(side_effect=lambda uri, *args: (200, json.dumps(documents[uri]).encode()) if uri in documents
                 else (404, b''))
    monkeypatch.setattr(entitlement, 'signed_get_capped', fetch)
    monkeypatch.setattr(entitlement, 'instance_actor_signing', lambda domain: ('our-private-key', 'our-key-id'))
    return SimpleNamespace(post=post, author=author, lemmy=lemmy, masto=masto, fetch=fetch, documents=documents,
                           lemmy_signer=SimpleNamespace(private_key=lemmy_private, ap_profile_id=LEMMY),
                           lemmy_public=lemmy_public,
                           masto_signer=SimpleNamespace(private_key=masto_private, ap_profile_id=MASTODON))


def get_post(app, peers, signer, key_id=None):
    return signed_ap_get(app, f'/post/{peers.post.id}', signer, UA, key_id=key_id)


def test_lemmys_site_actor_is_learned_and_served(app, peers):
    response = get_post(app, peers, peers.lemmy_signer)

    assert response.status_code == 200
    peers.fetch.assert_called_once()
    assert peers.fetch.call_args.args[:3] == (LEMMY, 'our-private-key', 'our-key-id')
    instance = db.session.get(Instance, peers.lemmy.id)
    assert (instance.server_actor_id, instance.server_actor_public_key) == (LEMMY, peers.lemmy_public)
    assert instance.server_actor_key_at is not None


def test_mastodons_instance_actor_is_learned_too(app, peers):
    assert get_post(app, peers, peers.masto_signer).status_code == 200
    assert db.session.get(Instance, peers.masto.id).server_actor_id == MASTODON


def test_a_gotosocial_instance_actor_signing_with_its_path_key_id_is_learned(app, peers):
    """GoToSocial's instance actor is '/users/<its host>' and its keyId '<actor>/main-key', a path and not a fragment.
    """
    gts_actor = 'https://gts.example/users/gts.example'
    gts_key_id = f'{gts_actor}/main-key'
    gts_private, gts_public = a_keypair()
    gts = make_instance('gts.example', software='gotosocial')
    peers.documents[gts_actor] = server_actor(gts_actor, gts_public, key_id=gts_key_id, type='Person')
    signer = SimpleNamespace(private_key=gts_private, ap_profile_id=gts_actor)

    assert get_post(app, peers, signer, key_id=gts_key_id).status_code == 200
    assert peers.fetch.call_args.args[0] == gts_actor
    assert db.session.get(Instance, gts.id).server_actor_id == gts_actor


def test_a_learned_key_is_used_again_without_a_fetch(app, peers):
    get_post(app, peers, peers.lemmy_signer)
    peers.fetch.reset_mock()

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200
    peers.fetch.assert_not_called()


def test_a_server_actor_gets_the_full_actor_document(app, peers):
    response = signed_ap_get(app, f'/u/{peers.author.user_name}', peers.lemmy_signer, UA)

    assert response.status_code == 200
    assert {'outbox', 'followers', 'published'} <= set(response.json)


def test_a_rotated_key_is_fetched_again(app, peers, redis_double):
    peers.lemmy.server_actor_id = LEMMY
    peers.lemmy.server_actor_public_key = a_keypair()[1]
    db.session.commit()

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200
    assert db.session.get(Instance, peers.lemmy.id).server_actor_public_key == peers.lemmy_public


def test_a_key_stored_for_another_actor_of_that_server_is_not_used(app, peers):
    peers.lemmy.server_actor_id = 'https://lemmy.example/actor'
    peers.lemmy.server_actor_public_key = peers.lemmy_public
    db.session.commit()

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200
    peers.fetch.assert_called_once()   # learned afresh for the keyId's own actor
    assert db.session.get(Instance, peers.lemmy.id).server_actor_id == LEMMY


def test_a_server_never_met_is_not_fetched(app, peers):
    private_key, _public = a_keypair()
    stranger = SimpleNamespace(private_key=private_key, ap_profile_id='https://stranger.example/')

    assert get_post(app, peers, stranger).status_code == 401
    peers.fetch.assert_not_called()
    assert db.session.query(Instance).filter_by(domain='stranger.example').first() is None


def test_a_server_gone_for_good_is_not_fetched(app, peers):
    peers.lemmy.gone_forever = True
    db.session.commit()

    assert get_post(app, peers, peers.lemmy_signer).status_code == 401
    peers.fetch.assert_not_called()


def test_a_banned_server_is_not_fetched(app, peers):
    make_banned_instance('lemmy.example')

    assert get_post(app, peers, peers.lemmy_signer).status_code == 401
    peers.fetch.assert_not_called()


def test_a_server_off_the_allowlist_is_not_fetched(app, peers):
    set_setting('use_allowlist', True)

    assert get_post(app, peers, peers.lemmy_signer).status_code == 401
    peers.fetch.assert_not_called()


def test_a_bad_signature_is_refused_though_the_real_key_is_learned(app, peers):
    impostor = SimpleNamespace(private_key=a_keypair()[0], ap_profile_id=LEMMY)

    assert get_post(app, peers, impostor).status_code == 401
    assert db.session.get(Instance, peers.lemmy.id).server_actor_public_key == peers.lemmy_public


def test_an_unknown_account_on_a_known_server_is_still_refused(app, peers):
    """An account's document is not a server actor's: nothing is stored and the fetch stays unsigned."""
    private_key, public_key = a_keypair()
    ghost_id = 'https://lemmy.example/u/ghost'
    peers.documents[ghost_id] = server_actor(ghost_id, public_key, type='Person', name='ghost')
    ghost = SimpleNamespace(private_key=private_key, ap_profile_id=ghost_id)

    assert get_post(app, peers, ghost).status_code == 401
    assert db.session.get(Instance, peers.lemmy.id).server_actor_id is None


@pytest.mark.parametrize('outcome', [(404, b''), (200, None), (200, b'not json'), (200, b'[1, 2]'),
                                     httpx.ConnectError('down'), ValueError('refused uri')])
def test_a_failed_fetch_leaves_the_signer_unknown(app, peers, outcome):
    peers.fetch.side_effect = outcome if isinstance(outcome, Exception) else (lambda *args: outcome)

    assert get_post(app, peers, peers.lemmy_signer).status_code == 401
    assert db.session.get(Instance, peers.lemmy.id).server_actor_id is None


def test_no_instance_key_of_our_own_means_no_fetch(app, peers, monkeypatch):
    def missing(domain):
        raise MissingInstanceKey('no key')
    monkeypatch.setattr(entitlement, 'instance_actor_signing', missing)

    assert get_post(app, peers, peers.lemmy_signer).status_code == 401
    peers.fetch.assert_not_called()


def test_one_fetch_per_server_per_window(app, peers):
    peers.fetch.side_effect = lambda *args: (404, b'')

    get_post(app, peers, peers.lemmy_signer)
    get_post(app, peers, peers.lemmy_signer)

    assert peers.fetch.call_count == 1


def test_the_fetch_budget_is_shared_by_every_server(app, peers, monkeypatch):
    """The budget is counted per clock minute, so with the real clock the two requests could fall in different minutes
    and each get a fresh budget. A minute of its own has no boundary, and no count from any other test or worker.
    """
    from app import redis_client
    minute = 7_777_777
    monkeypatch.setattr(entitlement, 'time', SimpleNamespace(time=lambda: minute * 60 + 30))
    redis_client.delete(f'instance-signer-budget:{minute}')
    monkeypatch.setattr(entitlement, 'INSTANCE_SIGNER_FETCHES_PER_MINUTE', 1)

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200
    assert get_post(app, peers, peers.masto_signer).status_code == 401
    assert peers.fetch.call_count == 1


def test_without_secure_mode_nothing_is_fetched(app, peers):
    db.session.get(Site, 1).require_signed_fetch = False
    db.session.commit()

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200   # public: served to anyone
    peers.fetch.assert_not_called()


def _signed_context(app, signer, key_id=None):
    with patch('app.activitypub.signature.is_invalid_get_request_uri', return_value=False):
        _uri, headers, _body = HttpSignature.signed_request('https://test.piefed.local/post/1', None,
                                                            signer.private_key,
                                                            key_id or f'{signer.ap_profile_id}#main-key',
                                                            method='get', send_via_async=True)
    return app.test_request_context('/post/1', headers=headers)


def test_without_secure_mode_a_stored_server_key_still_identifies(app, peers):
    peers.lemmy.server_actor_id = LEMMY
    peers.lemmy.server_actor_public_key = peers.lemmy_public
    db.session.commit()
    with _signed_context(app, peers.lemmy_signer):
        g.site = SimpleNamespace(require_signed_fetch=False)
        try:
            assert instance_signer(f'{LEMMY}#main-key') == InstanceSigner(LEMMY, peers.lemmy.id)
        finally:
            g.pop('site', None)
    peers.fetch.assert_not_called()


def test_a_keyid_naming_no_server_is_nobody(app, peers):
    with _signed_context(app, peers.lemmy_signer):
        assert instance_signer('not-a-url') is None


@pytest.mark.parametrize('change', [
    {'id': 'https://lemmy.example/other'},                    # not the keyId's owner
    {'publicKey': {'id': f'{LEMMY}#other-key', 'owner': LEMMY, 'publicKeyPem': 'PEM'}},   # another key
    {'publicKey': {'id': f'{LEMMY}#main-key', 'owner': 'https://elsewhere.example/', 'publicKeyPem': 'PEM'}},
    {'publicKey': {'id': f'{LEMMY}#main-key', 'owner': LEMMY, 'publicKeyPem': ''}},
    {'publicKey': 'PEM'},
    {'publicKey': None},
])
def test_server_actor_key_refuses_what_is_not_that_servers_key(app, db_session, change):
    document = server_actor(LEMMY, 'PEM')
    document.update(change)

    assert server_actor_key(document, LEMMY, f'{LEMMY}#main-key') is None


def test_server_actor_key_refuses_an_account(app, db_session):
    account = 'https://lemmy.example/u/alice'

    assert server_actor_key(server_actor(account, 'PEM', name='alice', type='Person'), account,
                            f'{account}#main-key') is None


def test_server_actor_key_refuses_a_non_object(app, db_session):
    assert server_actor_key(['not', 'an', 'actor'], LEMMY, f'{LEMMY}#main-key') is None


def test_server_actor_key_finds_its_key_in_a_list(app, db_session):
    document = server_actor(LEMMY, 'PEM')
    document['publicKey'] = ['junk', {'id': f'{LEMMY}#old', 'owner': LEMMY, 'publicKeyPem': 'OLD'},
                             document['publicKey']]

    assert server_actor_key(document, LEMMY, f'{LEMMY}#main-key') == 'PEM'


def test_mastodons_actor_counts_as_a_server_actor_by_its_name(app, db_session):
    assert server_actor_key(server_actor(MASTODON, 'PEM'), MASTODON, f'{MASTODON}#main-key') == 'PEM'


def test_an_instance_signer_gets_the_host_rules_of_its_server(app, db_session):
    signer = InstanceSigner(LEMMY, 1)

    assert signer.public_url() == LEMMY
    assert audience_entitles(['https://lemmy.example/u/alice'], signer)
    assert not audience_entitles(['https://other.example/u/bob'], signer)
    assert audience_entitles([LEMMY], signer)


@pytest.mark.parametrize('key_id, expected', [
    ('https://lemmy.example/#main-key', 'https://lemmy.example/'),
    ('https://Masto.Example/actor#main-key', 'https://masto.example/actor'),
    ('https://mbin.example/i/actor#main-key', 'https://mbin.example/i/actor'),
    # GoToSocial publishes its key as '<actor>/main-key' (a path, not a fragment): the actor is the path before it
    ('https://gts.example/users/gts.example/main-key', 'https://gts.example/users/gts.example'),
    ('https://GTS.example/users/gts.example/main-key', 'https://gts.example/users/gts.example'),
    ('https://gts.example/users/gts.example#main-key', 'https://gts.example/users/gts.example'),
    ('https://gts.example/users/other.example/main-key', None),      # another server's name
    ('https://gts.example/users/gts.example/other-key', None),       # not GoToSocial's key path
    ('https://gts.example/users/gts.example/main-key/x', None),      # a longer path
    ('https://gts.example/users/gts.example/main-key/', None),       # a trailing slash
    ('https://gts.example/actor/main-key', None),                    # '/main-key' only after GoToSocial's actor path
    ('https://gts.example/main-key', None),
    ('https://gts.example/users/gts.example/main-key?x=1', None),    # a query
    ('https://gts.example/users/gts.example/../main-key', None),
    ('https://lemmy.example:8443/#main-key', None),                  # another port
    ('https://lemmy.example:443/#main-key', None),                   # an explicit port at all
    ('http://lemmy.example/#main-key', None),                        # not https
    ('https://user@lemmy.example/#main-key', None),                  # userinfo
    ('https://lemmy.example/?q=1#main-key', None),                   # a query
    ('https://lemmy.example/;p#main-key', None),                     # parameters
    ('https://lemmy.example/u/alice#main-key', None),                # an account
    ('https://lemmy.example/users/other.example#main-key', None),    # another server's name
    ('https://lemmy.example/admin/../#main-key', None),
    ('https://[::1#main-key', None),                                 # urlparse refuses it
    ('https:///#main-key', None),                                    # no host
    ('not-a-url', None),
])
def test_server_actor_url_takes_only_a_server_actors_shape(app, key_id, expected):
    assert server_actor_url(key_id) == expected


def test_a_keyid_of_another_shape_on_a_known_server_is_not_fetched(app, peers):
    private_key, _public = a_keypair()
    prober = SimpleNamespace(private_key=private_key, ap_profile_id='https://lemmy.example:8080/admin')

    assert get_post(app, peers, prober).status_code == 401
    peers.fetch.assert_not_called()


def test_a_failed_fetch_of_one_server_actor_does_not_hold_up_another(app, peers):
    """The rate key is the actor's URL, so a refused fetch of /actor on a server leaves its root actor learnable."""
    private_key, _public = a_keypair()
    get_post(app, peers, SimpleNamespace(private_key=private_key, ap_profile_id='https://lemmy.example/actor'))

    assert get_post(app, peers, peers.lemmy_signer).status_code == 200
    assert peers.fetch.call_count == 2
