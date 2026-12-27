"""User counts per domain. The site API and the instance chooser count the accounts of the domain they describe, which
on the local-only onion is the primary domain. The home page's counts follow the domain the page is on, and its cached
fragment is one per domain.
"""
import re

import pytest
from cachelib import SimpleCache
from flask import g

from app import cache, db
from app.api.alpha.views import site_instance_chooser_view, site_view
from app.models import Site, User, utcnow
from app.storefront import clear_domain_cache
from tests.test_per_domain_local_filter import _visit
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def crowd(app, two_domains):
    """101 active accounts on the primary domain and 103 on the onion. The home page shows its counts only above 100
    monthly users, and the two numbers tell whose accounts were counted.
    """
    first, onion = two_domains.domains
    now = utcnow()
    for domain, count in ((first, 101), (onion, 103)):
        db.session.add_all(User(user_name=f'{domain.domain[0]}crowd{n}', email=f'{n}@{domain.domain}', verified=True,
                                banned=False, deleted=False, last_seen=now, instance_id=domain.instance_id,
                                site_domain_id=domain.id, ap_profile_id=f'{domain.scheme}://{domain.domain}/u/x{n}')
                           for n in range(count))
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    return two_domains


def counted(domain):
    """How many local accounts are on the domain's instance row."""
    return User.query.filter(User.ap_id.is_(None), User.instance_id == domain.instance_id).count()


@pytest.mark.parametrize('on', [0, 1])
def test_the_site_api_and_the_instance_chooser_count_only_the_primary_domains_accounts(app, crowd, on):
    first = crowd.domains[0]
    with request_on(app, crowd.domains[on]):
        g.site, g.admin_ids = db.session.get(Site, 1), []
        assert site_view(None)['site']['user_count'] == counted(first) == 101
        assert site_instance_chooser_view()['mau'] == 101


def test_the_home_page_counts_follow_its_domain(app, crowd):
    for domain, expected in zip(crowd.domains, (101, 103)):
        with request_on(app, domain):
            site = db.session.get(Site, 1)
            assert (site.active_daily(), site.active_weekly(), site.active_monthly(), site.active_6monthly()) == \
                (expected,) * 4
    assert db.session.get(Site, 1).active_monthly() == 101   # no request: the primary domain's


def monthly_users(response):
    """The number of monthly users the home page shows."""
    return re.findall(r'(\d+) Monthly Users', response.get_data(as_text=True))[0]


@pytest.fixture
def fragment_cache(app, monkeypatch):
    """A real cache behind the {% cache %} fragment, which the test config's NullCache never keeps."""
    monkeypatch.setitem(app.extensions['cache'], cache, SimpleCache())
    yield
    clear_domain_cache()


def test_the_cached_home_page_counts_are_one_domains_each(app, crowd, fragment_cache):
    assert monthly_users(_visit(app, '/')) == '101'
    assert monthly_users(_visit(app, '/', onion=True)) == '103'
    assert monthly_users(_visit(app, '/')) == '101'
