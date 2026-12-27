"""Each federating domain is its own ActivityPub server, with its own instance actor key and its own URLs for what it
federates. The primary domain is named by SERVER_URL and signs with the key of Site row 1.
"""
import importlib.util
import re
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from sqlalchemy import inspect, text

from app import db
from app.federation_urls import (MissingInstanceKey, activity_id, domain_of_url, federating_domain_of_url,
                                 instance_actor_signing, instance_actor_url, owner_base, owner_domain)
from app.models import Site, SiteDomain
from app.rsa_keys import RsaKeys
from app.storefront import clear_domain_cache, primary_domain, domain_for_host
from tests.factories import (a_keypair, make_chat_message, make_feed, make_instance, make_post, make_post_reply,
                             make_post_reply_vote, make_post_vote, make_user)
from tests.two_domains import FIRST, ONION, onion_request
from tests.schema_history import PrimaryAndDefault

SHOP = 'shop.example'
MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / 'd3a7e5c1f9b2_site_domain_keys.py'


def load_migration():
    """The migration that added the domains' keys, as a module."""
    spec = importlib.util.spec_from_file_location('site_domain_keys_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def shop(app, two_domains):
    """A second federating domain beside the primary one."""
    db.session.add(SiteDomain(domain=SHOP, scheme='https', federates=True))
    db.session.commit()
    clear_domain_cache()
    yield domain_for_host(SHOP)
    clear_domain_cache()


@pytest.fixture
def keyed_site(app, db_session):
    """Site row 1 with a key pair."""
    site = Site(name='Test Site', blocked_phrases='')
    site.private_key, site.public_key = a_keypair()
    db.session.add(site)
    db.session.commit()
    return site


def _signs_with(private_pem: str, public_pem: str) -> bool:
    """Whether the two keys are a pair."""
    private = serialization.load_pem_private_key(private_pem.encode(), password=None)
    public = serialization.load_pem_public_key(public_pem.encode())
    signature = private.sign(b'probe', padding.PKCS1v15(), hashes.SHA256())
    try:
        public.verify(signature, b'probe', padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        return False
    return True


def test_the_primary_domains_helpers_are_todays_literals(app, keyed_site, two_domains):
    server_url = app.config['SERVER_URL']
    default = primary_domain()
    assert instance_actor_url(default) == f'{server_url}/actor'
    assert instance_actor_signing(default) == (keyed_site.private_key, f'{server_url}/actor#main-key')
    assert activity_id('announce', default, 'Ab3') == f'{server_url}/activities/announce/Ab3'
    first_user = two_domains.local_user('firstling', two_domains.domains[0])
    assert owner_base(first_user) == server_url
    assert re.fullmatch(rf'{re.escape(server_url)}/activities/like/[0-9A-Za-z]{{15}}', activity_id('like', first_user))
    assert activity_id('like', first_user) != activity_id('like', first_user)


def test_a_synthesised_primary_signs_with_site_one(app, keyed_site):
    """With no site_domain rows the default is synthesised (no row id): it still reads Site row 1's key."""
    assert instance_actor_signing(primary_domain()) == (keyed_site.private_key,
                                                        f"{app.config['SERVER_URL']}/actor#main-key")


def test_a_shop_rows_owner_is_the_shop(app, shop, two_domains):
    first = two_domains.domains[0]
    bob, first_bob = two_domains.local_user('bob', shop), two_domains.local_user('firstbob', first)
    art = two_domains.local_community('art', shop)
    post = make_post(art, bob, ap_id=f'https://{SHOP}/post/1')
    reply = make_post_reply(post, bob)
    message = make_chat_message(bob, first_bob, ap_id=f'https://{SHOP}/private_message/1')
    first_post = make_post(art, first_bob, ap_id='https://test.piefed.local/post/2')
    post_vote, reply_vote = make_post_vote(bob, first_post, 1.0), make_post_reply_vote(bob, reply, 1.0)
    for row in (bob, art, post, reply, message, post_vote, reply_vote, shop):
        assert owner_domain(row) == shop, row
        assert owner_base(row) == f'https://{SHOP}', row
    # A row on the shop's community is the author's: the primary domain's own post there is the primary domain's
    assert owner_domain(first_post) == first
    assert owner_domain(make_post_vote(first_bob, post, 1.0)) == first


def test_a_remote_authors_rows_have_no_owner_here(app, shop, two_domains):
    peer = make_instance('peer.example')
    remote = make_user(peer, 'remote')
    art = two_domains.local_community('art', shop)
    post = make_post(art, remote, ap_id='https://peer.example/p/1')
    for row in (remote, post, make_post_reply(post, remote), make_post_vote(remote, post, 1.0)):
        assert owner_domain(row) is None, row
        with pytest.raises(ValueError):
            owner_base(row)
        with pytest.raises(ValueError):
            activity_id('like', row)


def test_a_feed_is_the_primary_domains(app, shop, two_domains):
    local_feed = make_feed(two_domains.instance, 'myfeed', local=True)
    assert owner_domain(local_feed) == primary_domain()
    assert owner_domain(make_feed(make_instance('peer.example'), 'theirs')) is None


def test_an_unknown_owner_is_an_error(app, shop):
    with pytest.raises(TypeError):
        owner_domain(object())


def test_the_owner_not_the_request_decides(app, shop, two_domains):
    bob = two_domains.local_user('bob', shop)
    assert owner_domain(bob) == shop                   # no request at all: a Celery task
    with onion_request(app):
        assert owner_domain(bob) == shop               # a request on another storefront
        assert activity_id('follow', bob, 'tok') == f'https://{SHOP}/activities/follow/tok'


@pytest.mark.parametrize('url, expected', [
    (f'https://{SHOP}/u/bob', SHOP),
    (f'https://{SHOP.upper()}/c/art', SHOP),
    (f'http://{SHOP}/post/1', SHOP),
    ('https://test.piefed.local/post/1', FIRST),
    (f'https://{SHOP}.evil/u/bob', None),
    (f'https://evil.{SHOP}/u/bob', None),
    (f'https://evil.example/{SHOP}', None),
    (f'https://bob@{SHOP}/u/bob', None),
    (f'https://{SHOP}:8443/u/bob', None),
    (f'https://{SHOP}:80/u/bob', None),           # http's default port, on https
    (f'http://{SHOP}:443/u/bob', None),
    (f'https://{SHOP}:443/u/bob', SHOP),          # the scheme's default port, as is_local_host reads it
    (f'http://{SHOP}:80/u/bob', SHOP),
    (f'https://{SHOP}./u/bob', SHOP),             # a trailing dot, as is_local_host reads it
    (f'https://{SHOP}.:443/u/bob', SHOP),
    (f'//{SHOP}/x', None),                        # no scheme: not a URL a peer fetches
    (f'gopher://{SHOP}/', None),
    (f'javascript://{SHOP}/%0aalert(1)', None),
    (f'ftp://{SHOP}/', None),
    (f'HTTPS://{SHOP}/u/bob', SHOP),
    ('https://peer.example/u/bob', None),
    ('not a url', None),
    ('https://[::1/x', None),
    ('', None),
    (None, None),
])
def test_domain_of_url_is_an_exact_authority_match(app, shop, url, expected):
    found = domain_of_url(url)
    assert (found.domain if found else None) == expected


def test_only_a_federating_domain_is_a_federating_domain_of_a_url(app, shop):
    """The onion is hosted, so domain_of_url names it; it never federates, so federating_domain_of_url does not."""
    onion_url = f'http://{ONION}/u/bob'
    assert domain_of_url(onion_url).domain == ONION
    assert federating_domain_of_url(onion_url) is None
    assert federating_domain_of_url(f'https://{SHOP}/u/bob') == shop
    assert federating_domain_of_url('https://test.piefed.local/post/1') == primary_domain()
    assert federating_domain_of_url('https://peer.example/u/bob') is None


def test_a_new_sister_domain_gets_its_own_key_pair_and_the_default_none(app, shop):
    rows = {row.domain: row for row in db.session.query(SiteDomain)}
    for domain in (SHOP, ONION):
        row = rows[domain]
        assert row.private_key.startswith('-----BEGIN PRIVATE KEY-----'), domain
        assert _signs_with(row.private_key, row.public_key), domain
    assert rows[SHOP].private_key != rows[ONION].private_key
    assert (rows[FIRST].private_key, rows[FIRST].public_key) == (None, None)


def test_a_domain_given_a_key_keeps_it(app, db_session):
    private_key, public_key = a_keypair()
    db.session.add(SiteDomain(domain=SHOP, private_key=private_key, public_key=public_key))
    db.session.commit()
    row = db.session.query(SiteDomain).filter_by(domain=SHOP).one()
    assert (row.private_key, row.public_key) == (private_key, public_key)


def test_the_shops_instance_actor_signs_with_the_shops_key(app, keyed_site, shop):
    row = db.session.get(SiteDomain, shop.id)
    private_key, key_id = instance_actor_signing(shop)
    assert (private_key, key_id) == (row.private_key, f'https://{SHOP}/actor#main-key')
    assert instance_actor_url(shop) == f'https://{SHOP}/actor'
    assert _signs_with(private_key, row.public_key)
    assert not _signs_with(private_key, keyed_site.public_key)


def test_a_domain_with_no_key_does_not_sign(app, db_session, shop):
    db.session.execute(text('UPDATE site_domain SET private_key = NULL, public_key = NULL WHERE id = :id'),
                       {'id': shop.id})
    db.session.commit()
    with pytest.raises(MissingInstanceKey) as refusal:
        instance_actor_signing(shop)
    assert SHOP in str(refusal.value) and 'PRIVATE' not in str(refusal.value)
    with pytest.raises(MissingInstanceKey):
        instance_actor_signing(primary_domain())   # no Site row 1 at all


def test_the_hook_makes_keys_with_the_real_generator(app, db_session, pooled_domain_keys, monkeypatch):
    """The suite hands the hook ready-made keys (conftest's pooled_domain_keys). With the real class back, the hook
    makes a fresh pair of its own.
    """
    assert pooled_domain_keys is RsaKeys
    monkeypatch.setattr('app.models.RsaKeys', RsaKeys)
    db.session.add(SiteDomain(domain=SHOP))
    db.session.commit()
    row = db.session.query(SiteDomain).filter_by(domain=SHOP).one()
    assert _signs_with(row.private_key, row.public_key)
    assert row.private_key not in {a_keypair()[0] for _ in range(32)}


def test_the_key_is_read_on_demand_not_cached(app, keyed_site, shop):
    """The cached DomainInfo carries no key: a rotated key is used at once."""
    assert not any('key' in field for field in type(shop)._fields)
    private_key, public_key = a_keypair()
    row = db.session.get(SiteDomain, shop.id)
    row.private_key, row.public_key = private_key, public_key
    db.session.commit()
    assert instance_actor_signing(shop)[0] == private_key


def test_the_revision_chain():
    migration = load_migration()
    assert (migration.revision, migration.down_revision) == ('d3a7e5c1f9b2', 'c8f4d2a6b9e1')


def test_the_key_columns_are_nullable_text(app, db_session):
    with db.engine.connect() as connection:
        columns = {c['name']: c for c in inspect(connection).get_columns('site_domain')}
    for name in ('public_key', 'private_key'):
        assert columns[name]['nullable'] is True
        assert str(columns[name]['type']) == 'TEXT'


def _keys(connection):
    """Each domain's private and public key."""
    return {domain: (private_key, public_key) for domain, private_key, public_key in connection.execute(
        text('SELECT domain, private_key, public_key FROM site_domain'))}


def test_the_upgrade_backfills_every_sister_domain_and_is_idempotent(app, shop):
    db.session.close()
    migration = load_migration()
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            with Operations.context(MigrationContext.configure(connection)):
                PrimaryAndDefault().downgrade()
                migration.downgrade()
                assert 'private_key' not in {c['name'] for c in inspect(connection).get_columns('site_domain')}
                migration.upgrade()
                first = _keys(connection)
                migration.backfill_keys(connection)   # run again: nothing that has a key changes
                again = _keys(connection)
                connection.execute(text('UPDATE site_domain SET private_key = NULL, public_key = NULL '
                                        'WHERE domain = :d'), {'d': ONION})
                migration.backfill_keys(connection)
                refilled = _keys(connection)
        finally:
            transaction.rollback()
    assert first[FIRST] == (None, None)
    for domain in (SHOP, ONION):
        assert _signs_with(*first[domain]), domain
    assert first[SHOP] != first[ONION]
    assert again == first
    assert refilled[SHOP] == first[SHOP] and refilled[FIRST] == (None, None)
    assert _signs_with(*refilled[ONION]) and refilled[ONION] != first[ONION]
