"""Feeds whose parents form a loop: none can be made, and every walk over parents ends where one is stored already. And
which feeds a remote feed may take as its children."""
import signal
from contextlib import contextmanager

import pytest

from app import db
from app.activitypub.util import populate_child_feed_worker
from app.feed.util import feeds_for_form
from app.models import Feed
from app.shared.feed import get_all_child_feed_ids
from tests.factories import make_feed, make_instance, make_local_feed, make_site, make_user, web_ctx


@contextmanager
def ends_soon():
    """Fails what runs inside once it has run for 10 seconds, where a walk without an end would hang the suite."""
    def give_up(*_args):
        raise AssertionError('the walk over the parents does not end')
    before = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(10)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


@pytest.fixture
def family(app, db_session):
    """An owner with a feed, its child and its grandchild, and one feed beside them."""
    make_site()
    instance = make_instance('home.example')
    make_user(instance, 'first', local=True)   # user 1 is an admin
    owner = make_user(instance, 'owner', local=True)
    feeds = [make_local_feed(name, public=True, user=owner) for name in ('top', 'middle', 'bottom', 'beside')]
    top, middle, bottom, _beside = feeds
    middle.parent_feed_id = top.id
    bottom.parent_feed_id = middle.id
    db.session.commit()
    return owner, *feeds


def _offered(owner, feed):
    return {feed_id for feed_id, _title in feeds_for_form(feed.id, owner.id, feed.home_domain())}


def test_a_feed_is_offered_no_parent_from_below_it(app, family):
    owner, top, middle, bottom, beside = family
    with web_ctx(app, owner):
        assert _offered(owner, top) == {0, beside.id}
        assert _offered(owner, middle) == {0, top.id, beside.id}
        assert _offered(owner, bottom) == {0, top.id, middle.id, beside.id}


def test_the_walks_give_each_feed_once_in_order(app, family):
    owner, top, middle, bottom, _beside = family
    with web_ctx(app, owner):
        assert bottom.ancestors() == [middle, top]
        assert bottom.path() == 'top/middle/bottom'
        assert get_all_child_feed_ids(top) == [top.id, middle.id, bottom.id]


def test_the_walks_end_in_a_stored_loop(app, family):
    owner, top, middle, bottom, _beside = family
    top.parent_feed_id = bottom.id
    db.session.commit()
    with web_ctx(app, owner), ends_soon():
        assert top.ancestors() == [bottom, middle]
        assert top.path() == 'middle/bottom/top'
        assert get_all_child_feed_ids(top) == [top.id, middle.id, bottom.id]


def test_the_page_of_a_feed_in_a_loop_is_answered(app, family):
    _owner, top, middle, _bottom, _beside = family
    top.parent_feed_id = middle.id
    top.show_posts_in_children = True
    db.session.commit()
    with ends_soon():
        assert app.test_client().get('/f/top').status_code == 200


@pytest.mark.parametrize('claimed', ['a', 'b', 'c'])
def test_a_peers_child_feed_never_makes_a_loop(app, db_session, claimed):
    """`b` is below `a`. When `b` lists itself or `a` as its child, nothing changes; another feed becomes its child."""
    make_site()
    peer = make_instance('peer.example')
    ids = {name: make_feed(peer, name).id for name in 'abc'}
    db.session.get(Feed, ids['b']).parent_feed_id = ids['a']
    db.session.commit()
    with ends_soon():
        populate_child_feed_worker(ids['b'], f'https://peer.example/f/{claimed}')
    parents = {name: db.session.get(Feed, feed_id).parent_feed_id for name, feed_id in ids.items()}
    assert parents == {'a': None, 'b': ids['a'], 'c': ids['b'] if claimed == 'c' else None}


def test_a_peer_takes_no_other_servers_feed_as_its_child(app, family):
    """Neither a member's feed here nor a third server's: it would show under the peer's in paths and on its page."""
    _owner, _top, _middle, _bottom, ours = family
    theirs = make_feed(make_instance('third.example'), 'theirs')
    parent_id = make_feed(make_instance('peer.example'), 'claims').id
    ids = [ours.id, theirs.id]
    populate_child_feed_worker(parent_id, f"{app.config['SERVER_URL']}/f/beside")
    populate_child_feed_worker(parent_id, 'https://third.example/f/theirs')
    assert [db.session.get(Feed, feed_id).parent_feed_id for feed_id in ids] == [None, None]
