"""The helpers of app/feed/util.py: finding a feed by its address, the parent choices and communities box of the feed
form, and the backfill of a new feed's communities.

search_for_feed sleeps 3 to 10 seconds before it retries (`retry=True`, for Celery callers only), so tests that reach
the retry patch `app.feed.util.sleep`.
"""
import httpx
import pytest
from unittest.mock import MagicMock, patch

from app import db
from app.feed.util import (actor_to_feed, feed_communities_for_edit, feeds_for_form,
                           initialise_new_communities, search_for_feed)
from app.models import BannedInstances, Community, Feed, FeedItem
from app.storefront import primary_domain
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    owner = make_user(instance, 'feedowner', local=True)
    return instance, owner


def _feed(user, name, **kwargs):
    kwargs.setdefault('public', True)
    feed = Feed(user_id=user.id, title=kwargs.pop('title', name), name=name,
                machine_name=name, instance_id=1,
                ap_profile_id=f'https://test.piefed.local/f/{name}',
                ap_public_url=f'https://test.piefed.local/f/{name}', **kwargs)
    db.session.add(feed)
    db.session.commit()
    return feed


@pytest.mark.parametrize('address', ['~name@host@extra', '~nohost'])
def test_searching_for_a_feed_rejects_an_address_that_is_not_one(app, db_session, address):
    """feed_add_remote passes on any `~...@...` string, so an address with two '@' or none must be refused and not
    raise.
    """
    _seed()
    with app.test_request_context('/'):
        assert search_for_feed(address, signed_in=True) is None


def test_searching_for_a_local_feed_returns_it_without_fetching(app, db_session):
    instance, owner = _seed()
    feed = _feed(owner, 'localfeed')
    server = app.config['SERVER_NAME']

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request') as get:
            found = search_for_feed(f'~localfeed@{server}', signed_in=True)

    assert found.id == feed.id
    assert get.call_count == 0


def test_a_banned_instance_is_refused_with_its_reason(app, db_session):
    """The messages are compared whole, as the one without a reason is a prefix of the one with 'Reason: None' after it.
    The two domains differ, so a lookup that ignored the domain would show.
    """
    _seed()
    db.session.add(BannedInstances(domain='blocked.example', reason='spam'))
    db.session.add(BannedInstances(domain='quiet.example'))
    db.session.commit()

    with app.test_request_context('/'):
        with pytest.raises(Exception) as with_reason:
            search_for_feed('~afeed@blocked.example', signed_in=True)
        with pytest.raises(Exception) as without_reason:
            search_for_feed('~afeed@quiet.example', signed_in=True)

    assert str(with_reason.value) == 'blocked.example is blocked. Reason: spam'
    assert str(without_reason.value) == 'quiet.example is blocked.'


def test_a_known_remote_feed_is_returned_without_fetching(app, db_session):
    instance, owner = _seed()
    make_instance('remote.example', software='piefed')
    feed = _feed(owner, 'remotefeed', ap_id='remotefeed@remote.example')

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request') as get:
            found = search_for_feed('~remotefeed@remote.example', signed_in=True)

    assert found.id == feed.id
    assert get.call_count == 0


def test_an_unknown_feed_is_not_fetched_when_fetching_is_off(app, db_session):
    """allow_fetch=False is how a caller asks whether the feed is known here already."""
    _seed()
    with app.test_request_context('/'):
        with patch('app.feed.util.get_request') as get:
            assert search_for_feed('~unknown@remote.example', allow_fetch=False, signed_in=True) is None
    assert get.call_count == 0


def _webfinger_response(status_code=200, links=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = {'links': links if links is not None else [
        {'rel': 'self', 'type': 'application/activity+json',
         'href': 'https://remote.example/f/remotefeed'}]}
    return response


def _actor_response(status_code=200, actor_type='Feed'):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = {'type': actor_type, 'preferredUsername': 'remotefeed'}
    return response


def test_an_unknown_feed_is_fetched_through_webfinger(app, db_session):
    """The whole walk: webfinger, its `self` link, the actor, then the backfill. actor_json_to_model is patched, and its
    name and server are asserted, as a swapped pair is what the walk could get wrong.
    """
    instance, owner = _seed()
    feed = _feed(owner, 'remotefeed')

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request',
                   side_effect=[_webfinger_response(), _actor_response()]) as get, \
                patch('app.feed.util.actor_json_to_model', return_value=feed) as to_model, \
                patch('app.feed.util.initialise_new_communities') as initialise:
            found = search_for_feed('~remotefeed@remote.example', signed_in=True)

    assert found.id == feed.id
    assert get.call_args_list[0].args == ('https://remote.example/.well-known/webfinger',)
    assert get.call_args_list[0].kwargs['params'] == {
        'resource': 'acct:~remotefeed@remote.example'}
    assert get.call_args_list[1].args == ('https://remote.example/f/remotefeed',)
    assert to_model.call_args.args[1:] == ('remotefeed', 'remote.example')
    assert initialise.call_count == 1


@pytest.mark.parametrize('document', [
    'not a document',  # subscripting it raises a TypeError
    42,
    None,
    ['links'],  # has no `.get`
    {},
    {'links': 'https://remote.example/f/remotefeed'},  # iterates as characters
    {'links': 42},
    {'links': None},
])
def test_a_webfinger_document_this_shape_cannot_walk(app, db_session, document):
    """The document comes from a remote host, so its shape is not to be trusted. One that leads to no actor gives None.
    """
    instance, owner = _seed()
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = document

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request', side_effect=[response]) as get:
            assert search_for_feed('~remotefeed@remote.example', signed_in=True) is None

    assert get.call_count == 1


def test_a_links_entry_that_is_not_an_object_is_skipped(app, db_session):
    """A real entry after the junk ones must still be found."""
    instance, owner = _seed()
    feed = _feed(owner, 'remotefeed')
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {'links': [
        'https://remote.example/rel/1',
        42,
        {'rel': 'self', 'type': 'application/activity+json',
         'href': 'https://remote.example/f/remotefeed'}]}

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request',
                   side_effect=[response, _actor_response()]), \
                patch('app.feed.util.actor_json_to_model', return_value=feed), \
                patch('app.feed.util.initialise_new_communities'):
            found = search_for_feed('~remotefeed@remote.example', signed_in=True)

    assert found.id == feed.id


def test_a_webfinger_failure_on_the_request_path_is_not_retried(app, db_session):
    """A sleep here would hold up the request thread."""
    _seed()

    with app.test_request_context('/'):
        with patch('app.feed.util.sleep') as slept, \
                patch('app.feed.util.get_request',
                      side_effect=httpx.HTTPError('boom')) as get:
            assert search_for_feed('~remotefeed@remote.example', signed_in=True) is None
        assert slept.call_count == 0
        assert get.call_count == 1


def test_a_webfinger_failure_is_retried_once_after_a_sleep_when_asked(app, db_session):
    """The first half succeeds on the retry, and the second fails twice and gives up."""
    _seed()

    with app.test_request_context('/'):
        with patch('app.feed.util.sleep') as slept, \
                patch('app.feed.util.get_request',
                      side_effect=[httpx.HTTPError('boom'), _webfinger_response(),
                                   _actor_response()]) as get, \
                patch('app.feed.util.actor_json_to_model', return_value=None):
            assert search_for_feed('~remotefeed@remote.example', retry=True, signed_in=True) is None
        assert slept.call_count == 1
        assert get.call_count == 3

    with app.test_request_context('/'):
        with patch('app.feed.util.sleep') as slept, \
                patch('app.feed.util.get_request',
                      side_effect=httpx.HTTPError('boom')) as get:
            assert search_for_feed('~remotefeed@remote.example', retry=True, signed_in=True) is None
        assert slept.call_count == 1
        assert get.call_count == 2


@pytest.mark.parametrize('webfinger_status, links, actor_status, actor_type, description', [
    (404, None, 200, 'Feed', 'webfinger says no'),
    (200, [{'href': 'https://remote.example/f/remotefeed'}], 200, 'Feed', 'no rel'),
    (200, [{'rel': 'alternate', 'type': 'text/html',
            'href': 'https://remote.example/f/remotefeed'}], 200, 'Feed', 'wrong rel'),
    (200, None, 404, 'Feed', 'actor fetch fails'),
    (200, None, 200, 'Person', 'not a feed'),
])
def test_the_webfinger_walk_gives_up_at_each_step(app, db_session, webfinger_status,
                                                  links, actor_status, actor_type,
                                                  description):
    """One row for each step that can end the walk. Every row gives None, so the call count of actor_json_to_model tells
    how far it went.
    """
    _seed()

    with app.test_request_context('/'):
        with patch('app.feed.util.sleep'), \
                patch('app.feed.util.get_request',
                      side_effect=[_webfinger_response(webfinger_status, links),
                                   _actor_response(actor_status, actor_type)]), \
                patch('app.feed.util.actor_json_to_model') as to_model:
            assert search_for_feed('~remotefeed@remote.example', signed_in=True) is None

    if description in ('webfinger says no', 'no rel', 'wrong rel'):
        assert to_model.call_count == 0


def test_a_feed_the_actor_model_refuses_is_not_returned(app, db_session):
    _seed()

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request',
                   side_effect=[_webfinger_response(), _actor_response()]), \
                patch('app.feed.util.actor_json_to_model', return_value=None), \
                patch('app.feed.util.initialise_new_communities') as initialise:
            assert search_for_feed('~remotefeed@remote.example', signed_in=True) is None

    assert initialise.call_count == 0


def test_the_form_choices_list_the_tree_without_the_current_feed_and_what_is_below_it(app, db_session):
    """Three levels, the fewest that show the depth prefix growing. The current feed is a child here, as the recursive
    half leaves it out with a statement of its own.
    """
    instance, owner = _seed()
    top = _feed(owner, 'topfeed', title='Top')
    child = _feed(owner, 'childfeed', title='Child', parent_feed_id=top.id)
    _feed(owner, 'grandchildfeed', title='Grandchild', parent_feed_id=child.id)

    with app.test_request_context('/'):
        for_a_new_feed = [label for _, label in feeds_for_form(0, owner.id, primary_domain())]
        for_the_child = [label for _, label in feeds_for_form(child.id, owner.id, primary_domain())]

    assert for_a_new_feed == ['None', 'Top', '-- Child', '---- Grandchild']
    assert for_the_child == ['None', 'Top']


def test_the_form_choices_skip_the_current_feed_at_the_top_level(app, db_session):
    """The same rule in the half that is not recursive."""
    instance, owner = _seed()
    top = _feed(owner, 'topfeed', title='Top')
    _feed(owner, 'otherfeed', title='Other')

    with app.test_request_context('/'):
        labels = [label for _, label in feeds_for_form(top.id, owner.id, primary_domain())]

    assert 'Top' not in labels
    assert 'Other' in labels


@pytest.mark.parametrize('actor, expected', [
    ('remotefeed@remote.example', 'remote'),
    ('localfeed', 'local'),
    ('LocalFeed', 'local'),
    ('  localfeed  ', 'local'),
])
def test_actor_to_feed_resolves_both_address_shapes(app, db_session, actor, expected):
    """A bare name is a local feed's, in any case and with spaces around it; a full handle is a remote feed's."""
    instance, owner = _seed()
    make_instance('remote.example', software='piefed')
    local = _feed(owner, 'localfeed')
    remote = _feed(owner, 'remotefeed', ap_id='remotefeed@remote.example')

    with app.test_request_context('/'):
        found = actor_to_feed(actor)

    assert found.id == (remote.id if expected == 'remote' else local.id)


@pytest.mark.parametrize('lookup', ['bare', 'local-shortcut'])
def test_a_remote_feed_does_not_answer_a_local_name_lookup(app, db_session, lookup):
    """A lookup by local name must not find a remote feed. The remote feed is the only one with that name, so a missing
    filter shows as a hit.
    """
    instance, owner = _seed()
    make_instance('remote.example', software='piefed')
    _feed(owner, 'onlyremote', ap_id='onlyremote@remote.example')
    server = app.config['SERVER_NAME']

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request') as get, \
                patch('app.feed.util.sleep'):
            if lookup == 'bare':
                assert actor_to_feed('onlyremote') is None
            else:
                assert search_for_feed(f'~onlyremote@{server}', signed_in=True) is None
    assert get.call_count == 0


def test_actor_to_feed_returns_nothing_for_an_unknown_name(app, db_session):
    _seed()
    with app.test_request_context('/'):
        assert actor_to_feed('nosuchfeed') is None


def test_the_edit_form_lists_a_feeds_communities_sorted_and_qualified(app, db_session):
    """The communities are added in reverse order so that the sort shows, and the banned one is in the same feed as the
    others.
    """
    instance, owner = _seed()
    feed = _feed(owner, 'listfeed')
    server = app.config['SERVER_NAME']
    remote = make_community(name='zulu', host='remote.example')
    remote.ap_id = 'zulu@remote.example'
    local = make_community(name='alpha', host=server)
    banned = make_community(name='mike', host=server)
    banned.banned = True
    db.session.add_all([FeedItem(feed_id=feed.id, community_id=remote.id),
                        FeedItem(feed_id=feed.id, community_id=local.id),
                        FeedItem(feed_id=feed.id, community_id=banned.id)])
    db.session.commit()

    with app.test_request_context('/'):
        result = feed_communities_for_edit(feed.id)

    lines = result.split('\n')
    assert lines == sorted(lines)
    assert f'alpha@{server}' in lines
    assert any(line.endswith('@remote.example') for line in lines)
    assert not any('mike' in line for line in lines)


def test_a_feed_with_no_communities_initialises_nothing(app, db_session):
    instance, owner = _seed()
    feed = _feed(owner, 'emptyfeed')
    feed.num_communities = 0
    db.session.commit()

    with patch('app.feed.util.retrieve_mods_and_backfill') as backfill:
        initialise_new_communities(feed)

    assert backfill.call_count == 0


def test_a_stale_community_count_stops_the_backfill(app, db_session):
    """The early return reads the counter `num_communities` and not the rows. Code that adds FeedItem rows without
    raising the counter gets no backfill.
    """
    instance, owner = _seed()
    feed = _feed(owner, 'stalefeed')
    community = make_community(name='alpha', host='remote.example')
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    feed.num_communities = 0
    db.session.commit()

    with app.test_request_context('/'):
        with patch('app.feed.util.retrieve_mods_and_backfill') as backfill:
            initialise_new_communities(feed)

    assert backfill.call_count == 0
    assert backfill.delay.call_count == 0


@pytest.mark.parametrize('debug, expected_inline, expected_delayed', [
    (True, 1, 0),
    (False, 0, 2),
])
def test_new_communities_are_backfilled_once_in_debug_and_all_of_them_otherwise(
        app, db_session, debug, expected_inline, expected_delayed):
    """In debug only the first empty community is backfilled, on purpose. The third community has posts, so it is
    skipped in both modes.
    """
    instance, owner = _seed()
    feed = _feed(owner, 'newfeed')
    first = make_community(name='alpha', host='remote.example')
    second = make_community(name='bravo', host='remote.example')
    already_full = make_community(name='charlie', host='remote.example')
    already_full.post_count = 5
    db.session.add_all([FeedItem(feed_id=feed.id, community_id=first.id),
                        FeedItem(feed_id=feed.id, community_id=second.id),
                        FeedItem(feed_id=feed.id, community_id=already_full.id)])
    feed.num_communities = 3
    db.session.commit()

    backfill = MagicMock()
    with app.test_request_context('/'):
        with patch('app.feed.util.retrieve_mods_and_backfill', backfill), \
                patch('app.feed.util.current_app', new_callable=MagicMock) as current_app_stub:
            current_app_stub.debug = debug
            initialise_new_communities(feed)

    assert backfill.call_count == expected_inline
    assert backfill.delay.call_count == expected_delayed
    calls = backfill.call_args_list if debug else backfill.delay.call_args_list
    assert all(call.args[0] != already_full.id for call in calls)


def test_searching_for_an_address_without_a_tilde_returns_nothing(app, db_session):
    """feed_add_remote adds the '~' itself. A caller that did not gets None, and not a lookup by bare name."""
    instance, owner = _seed()
    _feed(owner, 'localfeed')

    with app.test_request_context('/'):
        with patch('app.feed.util.get_request') as get:
            assert search_for_feed('localfeed', signed_in=True) is None
            assert search_for_feed('localfeed@remote.example', signed_in=True) is None

    assert get.call_count == 0
