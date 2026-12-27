"""A site hosting two domains, the primary domain and an onion, for tests of per-domain names.

`two_domains`, registered by tests/conftest.py, yields a `TwoDomains`. The onion has an instance row of its own
(`domains[1].instance_id`). `onion_request` and `primary_request` run a request context addressed to a domain.
"""
from contextlib import contextmanager
from typing import NamedTuple

import pytest
from flask import g

import app.activitypub.actor as ap_actor
import app.activitypub.util as ap_util
import app.community.util as community_util
import app.feed.util as feed_util
import app.user.utils as user_utils
from app import db
from app.models import Community, SiteDomain, User
from app.storefront import DomainInfo, clear_domain_cache, domain_for_host
from tests.factories import make_instance, make_user
from tests.test_onion_guard_limits import PROXY, a_session, onion_get

FIRST = 'test.piefed.local'      # the test app's SERVER_NAME
ONION = 'abc.onion'


class TwoDomains(NamedTuple):
    """The domains' `DomainInfo`, the primary domain's instance row, and factories that insert a local user or
    community straight into a domain. They skip the checks of a real registration, so a test can give two domains the
    same name.
    """
    domains: tuple[DomainInfo, DomainInfo]
    instance: object
    local_user: object
    local_community: object


@contextmanager
def request_on(app, domain: DomainInfo):
    """A request context addressed to `domain`."""
    with app.test_request_context():
        g.storefront = domain
        yield


@contextmanager
def onion_request(app):
    with request_on(app, domain_for_host(ONION)):
        yield


@contextmanager
def primary_request(app):
    with request_on(app, domain_for_host(FIRST)):
        yield


def routed_get(app, path, host=FIRST, headers=None):
    """GET `path` on `host`. The onion goes through the onion guard, with a session first as a browser has it. That
    needs `app.config['ONION_PROXY_IP'] = PROXY`, which the `three_domains` fixture sets.
    """
    client = app.test_client()
    if host == ONION:
        a_session(client)
        return onion_get(client, path, headers=headers)
    return client.get(path, headers=headers, base_url=f'https://{host}')


def register_local_only_onion() -> str:
    """Add the rows of the primary domain and the local-only onion without a fixture, for a test that needs only a URL
    on the onion. Returns the onion's origin.
    """
    if db.session.query(SiteDomain).filter_by(is_primary=True).first() is None:
        db.session.add(SiteDomain(domain=FIRST, scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain=ONION, scheme='http', federates=False))
    db.session.commit()
    clear_domain_cache()
    return f'http://{ONION}'


