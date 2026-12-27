"""Memos whose value pickles a class carry the shape of that class in their name.

The cache (files or Redis) outlives a deploy. An entry older code wrote holds the old shape: a shorter DomainInfo fails
to unpickle, and an old Post lacks the new columns. So new code must never read such an entry, nor rolled-back code a
newer one. The test config's cache is NullCache, so the tests that read an entry install a real one.
"""
import io
import logging
import pickle
import time
from collections import namedtuple

import pytest
from cachelib import SimpleCache

from app import MEMO_SHAPE, branding, cache, domain_config, memo_shape, models, shaped_memo_name, storefront
from app.branding import branding_for
from app.main.util import sidebar_active_communities, sidebar_new_communities
from app.storefront import DomainInfo, domain_rows, primary_domain
from app.models import Community
from app.utils import community_moderators, instance_sticky_posts, joined_communities, moderating_communities
from tests.factories import make_community, make_instance, make_user


@pytest.fixture
def real_cache(app, monkeypatch):
    """A working in-memory cache in place of the test config's NullCache."""
    backend = SimpleCache()
    monkeypatch.setitem(app.extensions['cache'], cache, backend)
    return backend


def _old_key(fn, *args):
    """The key `fn(*args)` had when memos were named by the function alone."""
    return cache._memoize_make_cache_key()(fn.uncached, *args)


def _v2_key(fn, *args):
    """The key `fn(*args)` had under memo shape v2."""
    return cache._memoize_make_cache_key(make_name=lambda name: f'{name}:v2')(fn.uncached, *args)


class _ShortDomainInfo(pickle.Pickler):
    """Pickles a DomainInfo the way an older class with fewer fields did: unpickling calls DomainInfo with that many
    arguments."""

    def __init__(self, out, fields: int):
        super().__init__(out, pickle.HIGHEST_PROTOCOL)
        self.fields = fields

    def reducer_override(self, obj):
        if isinstance(obj, DomainInfo):
            return DomainInfo, tuple(obj)[:self.fields]
        return NotImplemented


def _short_pickle(value, fields: int) -> bytes:
    out = io.BytesIO()
    _ShortDomainInfo(out, fields).dump(value)
    return out.getvalue()


@pytest.mark.parametrize('key, fields', [(_old_key, 6), (_v2_key, 7)])
def test_an_older_shorter_domain_rows_entry_is_never_read(db_session, real_cache, caplog, key, fields):
    """DomainInfo had 6 fields under the old name, before `id`, and 7 under v2, before `instance_id`."""
    old = (DomainInfo('example.org', 'https', True, True, False, 1, 1),)
    real_cache._cache[key(domain_rows)] = (time.time() + 300, _short_pickle(old, fields))
    with caplog.at_level(logging.ERROR):
        rows = domain_rows()
    assert 'Exception possibly due to cache backend' not in caplog.text
    assert rows and all(len(row) == len(DomainInfo._fields) for row in rows)


@pytest.mark.parametrize('fn, args', [
    (domain_rows, ()),
    (instance_sticky_posts, ('hot',)),
    (joined_communities, (1,)),
    (moderating_communities, (1,)),
    (sidebar_active_communities, (None,)),
    (sidebar_new_communities, (None,)),
    (community_moderators, (1,)),   # CommunityMember rows, each with its User loaded (lazy='joined')
])
def test_an_entry_under_the_old_name_is_ignored(db_session, real_cache, fn, args):
    real_cache.set(_old_key(fn, *args), 'OLD SHAPE', timeout=300)
    assert fn(*args) != 'OLD SHAPE'


def test_a_new_entry_is_not_under_the_old_name(db_session, real_cache):
    """Rolled-back code reads the old name and must find nothing there."""
    instance_sticky_posts('hot')
    assert real_cache.get(_old_key(instance_sticky_posts, 'hot')) is None


def test_a_communitys_moderators_entry_under_the_old_name_is_ignored(db_session, real_cache):
    """Community.moderators pickles CommunityMember rows, and each carries a full User."""
    make_user(make_instance('test.piefed.local'), 'founder', local=True)   # make_community's user_id=1
    community = make_community('memoed')
    real_cache.set(_old_key(Community.moderators, community), 'OLD SHAPE', timeout=300)
    assert community.moderators() != 'OLD SHAPE'


@pytest.fixture
def fresh_shape():
    """Has the memo shape worked out again, and forgotten after the test."""
    memo_shape.cache_clear()
    yield
    memo_shape.cache_clear()


def _v6_key(fn, *args):
    """The key `fn(*args)` had under memo shape v6, when the domain configuration had no `taglines`."""
    return cache._memoize_make_cache_key(make_name=lambda name: f'{name}:v6')(fn.uncached, *args)


def test_a_domain_configuration_the_code_before_taglines_left_is_never_read(site, real_cache, caplog):
    """Branding reads `taglines` from the memoized configuration, so an old entry without it is a KeyError."""
    domain = primary_domain()
    old = {name: value for name, value in domain_config._effective.uncached(domain.id, domain.is_default).items()
           if name != 'taglines'}
    real_cache.set(_v6_key(domain_config._effective, domain.id, domain.is_default), old, timeout=300)
    assert branding_for(domain).taglines == domain_config.resolve(None, models.default_config())['taglines']


def _named_tuple(cls, extra):
    """`cls` with one more field."""
    return namedtuple(cls.__name__, (*cls._fields, extra))


@pytest.mark.parametrize('change', [
    lambda mp: mp.setattr(models, 'TENANT_COLUMNS', (*models.TENANT_COLUMNS, 'a_new_setting')),
    lambda mp: mp.setattr(models, 'TENANT_COLUMNS', models.TENANT_COLUMNS[:-1]),
    lambda mp: mp.setattr(storefront, 'DomainInfo', _named_tuple(storefront.DomainInfo, 'a_new_field')),
    lambda mp: mp.setattr(branding, 'Branding', _named_tuple(branding.Branding, 'a_new_field')),
    lambda mp: mp.setattr(models, 'Post', models.PostReply),   # a shaped row with other columns
], ids=['setting added', 'setting dropped', 'DomainInfo field', 'Branding field', 'row columns'])
def test_a_change_to_what_memos_pickle_moves_them_to_a_new_name(fresh_shape, monkeypatch, change):
    """The name follows the fields, so there is no version to forget."""
    before = shaped_memo_name('fn')
    memo_shape.cache_clear()
    change(monkeypatch)
    assert shaped_memo_name('fn') != before


def test_the_name_is_the_same_while_nothing_changes(fresh_shape):
    """Every process (web, Celery) must agree on the name."""
    first = shaped_memo_name('fn')
    memo_shape.cache_clear()
    assert shaped_memo_name('fn') == first == f'fn:{MEMO_SHAPE}.{first.rsplit(".", 1)[1]}'
