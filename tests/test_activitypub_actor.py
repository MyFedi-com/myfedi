"""app/activitypub/actor.py and actor_lookup.py: finding, validating, fetching and refreshing remote actors.
Only a caller that passes retry=True gets a failed fetch retried.
"""
import pytest
from unittest.mock import patch

from app import db
from app.constants import AP_FETCH_ACCEPT
from app.activitypub.actor import create_actor_from_remote, fetch_actor_from_webfinger, fetch_remote_actor_data, \
    find_local_user, schedule_actor_refresh
from app.activitypub.actor_lookup import find_actor_by_url, find_remote_actor, validate_remote_actor
from app.models import Community, Feed, Site, User
from tests.factories import give_site_a_key, make_community, make_instance, make_local_feed, make_user
from tests.app_source import app_trees

pytestmark = pytest.mark.usefixtures('site')


class _Resp:
    """The parts of an httpx response these functions read. `closed` records whether the caller closed it."""

    def __init__(self, status_code=200, payload=None,
                 content_type='application/jrd+json', raises=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = {'Content-Type': content_type}
        self.closed = False
        self._raises = raises

    def json(self):
        if self._raises is not None:
            raise self._raises
        return self._payload

    def close(self):
        self.closed = True


def _seed():
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    return instance


def _webfinger(links):
    return _Resp(payload={'links': links})


def test_asking_for_a_feed_does_not_return_a_local_community(app, db_session):
    """A caller that asked for a feed would go on to treat the community as one."""
    _seed()
    community = make_community('microblogs')

    with app.test_request_context('/'):
        assert find_actor_by_url(community.ap_profile_id, feed_only=True) is None


def test_asking_for_a_community_does_not_return_a_local_feed(app, db_session):
    _seed()
    feed = make_local_feed('localfeed')

    with app.test_request_context('/'):
        assert find_actor_by_url(feed.ap_profile_id, community_only=True) is None


def test_a_local_community_is_still_found_when_it_is_what_was_asked_for(app, db_session):
    """So the two refusals above are not a branch that finds nothing."""
    _seed()
    community = make_community('microblogs')

    with app.test_request_context('/'):
        assert find_actor_by_url(community.ap_profile_id, community_only=True).id == community.id
        assert find_actor_by_url(community.ap_profile_id).id == community.id


def test_a_local_feed_is_still_found_when_it_is_what_was_asked_for(app, db_session):
    _seed()
    feed = make_local_feed('localfeed')

    with app.test_request_context('/'):
        assert find_actor_by_url(feed.ap_profile_id, feed_only=True).id == feed.id
        assert find_actor_by_url(feed.ap_profile_id).id == feed.id


def test_a_self_link_without_an_href_is_skipped(app, db_session):
    """A peer may advertise several self links. The usable one comes after the broken one, so that skipping differs from
    giving up."""
    _seed()
    links = [{'rel': 'self', 'type': 'application/activity+json'},
             {'rel': 'self', 'href': 'https://remote.example/u/alice'}]
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}

    responses = [_webfinger(links), _Resp(payload=actor)]
    with patch('app.activitypub.actor.get_request', side_effect=responses):
        with patch('app.activitypub.actor.time.sleep'):
            result = fetch_actor_from_webfinger('alice', 'remote.example')

    assert result == actor


def test_a_webfinger_reply_whose_only_self_link_is_broken_finds_nothing(app, db_session):
    _seed()
    links = [{'rel': 'self', 'type': 'application/activity+json'}]

    with patch('app.activitypub.actor.get_request', return_value=_webfinger(links)):
        with patch('app.activitypub.actor.time.sleep'):
            assert fetch_actor_from_webfinger('alice', 'remote.example') is None


def test_the_feed_webfinger_walk_skips_a_self_link_without_an_href(app, db_session):
    """app/feed/util.py has its own copy of the walk."""
    from app.feed.util import search_for_feed
    _seed()
    links = [{'rel': 'self', 'type': 'application/activity+json'},
             {'rel': 'self', 'href': 'https://remote.example/f/news'}]
    feed_json = {'type': 'Feed', 'id': 'https://remote.example/f/news',
                 'preferredUsername': 'news'}

    responses = [_Resp(payload={'links': links}), _Resp(payload=feed_json)]
    with patch('app.feed.util.get_request', side_effect=responses), \
         patch('app.feed.util.sleep'), \
         patch('app.feed.util.actor_json_to_model', return_value=None):
        # None stops the search right after the walk, which is all that is tested here.
        result = search_for_feed('~news@remote.example', signed_in=True)

    assert result is None


@pytest.mark.parametrize('response, why', [
    (_Resp(status_code=404), 'webfinger said no'),
    (_Resp(status_code=200, content_type='text/html'), 'the content type is not JSON'),
])
def test_the_webfinger_response_is_closed_on_every_path(app, db_session, response, why):
    """An unclosed response holds its pooled connection until garbage collection."""
    _seed()

    with patch('app.activitypub.actor.get_request', return_value=response):
        with patch('app.activitypub.actor.time.sleep'):
            assert fetch_actor_from_webfinger('alice', 'remote.example') is None

    assert response.closed is True


def test_the_public_collection_is_never_a_valid_actor(app, db_session):
    """It is the addressing constant every public activity carries, not an actor."""
    _seed()

    with app.test_request_context('/'):
        assert validate_remote_actor('https://www.w3.org/ns/activitystreams#Public') is False


def test_an_actor_string_with_no_host_at_all_is_refused(app, db_session):
    """A URL whose netloc urlparse refuses has no host, unlike a handle, whose host follows its '@'."""
    _seed()

    with app.test_request_context('/'):
        assert validate_remote_actor('https://[oops/u/alice') is False


def test_a_handle_resolves_its_host_before_the_instance_gate(app, db_session):
    """urlparse finds no host in a handle, so it comes from normalise_actor_string: a banned instance's handle is
    refused, as its URLs are."""
    from app.models import BannedInstances
    _seed()

    with app.test_request_context('/'):
        assert validate_remote_actor('alice@remote.example') is True

        db.session.add(BannedInstances(domain='remote.example'))
        db.session.commit()
        assert validate_remote_actor('alice@remote.example') is False


def test_a_banned_instance_is_refused(app, db_session):
    from app.models import BannedInstances
    _seed()
    db.session.add(BannedInstances(domain='remote.example'))
    db.session.commit()

    with app.test_request_context('/'):
        assert validate_remote_actor('https://remote.example/u/alice') is False


def test_an_allowlist_refuses_everything_not_on_it(app, db_session):
    """With use_allowlist on, an instance that nobody banned still has to be listed."""
    from app.models import AllowedInstances
    _seed()

    with app.test_request_context('/'):
        with patch('app.activitypub.actor_lookup.get_setting', return_value=True):
            assert validate_remote_actor('https://remote.example/u/alice') is False
            db.session.add(AllowedInstances(domain='remote.example'))
            db.session.commit()
            assert validate_remote_actor('https://remote.example/u/alice') is True


def test_an_actor_url_containing_a_blocked_word_is_refused(app, db_session):
    _seed()

    with app.test_request_context('/'):
        with patch('app.activitypub.actor_lookup.actor_contains_blocked_words', return_value=True):
            assert validate_remote_actor('https://remote.example/u/alice') is False


def test_a_banned_actor_is_refused_unless_the_caller_allows_banned(app, db_session):
    """The inbox allows banned actors so that a ban activity can reach one who is already banned."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.banned = True
    db.session.commit()

    with app.test_request_context('/'):
        assert validate_remote_actor(actor.ap_profile_id, actor) is False
        assert validate_remote_actor(actor.ap_profile_id, actor, allow_banned=True) is True


def test_a_deleted_user_is_refused_but_a_deleted_community_is_not_asked(app, db_session):
    """`deleted` is checked for users only."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    user = make_user(peer, 'alice', local=False)
    user.deleted = True
    community = Community(name='dupe', title='dupe', instance_id=peer.id,
                          ap_profile_id='https://remote.example/c/dupe',
                          ap_public_url='https://remote.example/c/dupe')
    community.deleted = True
    db.session.add(community)
    db.session.commit()

    with app.test_request_context('/'):
        assert validate_remote_actor(user.ap_profile_id, user) is False
        assert validate_remote_actor(community.ap_profile_id, community) is True


def test_a_user_whose_profile_carries_a_blocked_word_is_refused(app, db_session):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    user = make_user(peer, 'alice', local=False)

    with app.test_request_context('/'):
        with patch('app.activitypub.actor_lookup.actor_profile_contains_blocked_words',
                   return_value=True):
            assert validate_remote_actor(user.ap_profile_id, user) is False


def test_a_local_user_is_found_by_url_or_by_alt_name(app, db_session):
    """Only local rows (ap_id is None) match, so a remote user's alt name does not."""
    instance = _seed()
    local = make_user(instance, 'alice', local=True)
    # make_user leaves a local user's ap_profile_id None, and find_local_user splits the URL it is given.
    local.ap_profile_id = 'https://test.piefed.local/u/alice'
    local.alt_user_name = 'alice_alt'
    peer = make_instance('remote.example', software='lemmy')
    remote = make_user(peer, 'bob', local=False)
    remote.alt_user_name = 'bob_alt'
    db.session.commit()

    assert find_local_user(local.ap_profile_id).id == local.id
    assert find_local_user('https://test.piefed.local/u/alice_alt').id == local.id
    assert find_local_user('https://remote.example/u/bob_alt') is None


class TestAnAddressIsLocalOnlyByItsHost:
    """An address on another server that only mentions this site's name and `/u/`, `/c/`, `/f/` or `/b/` is that
    server's: read as ours, its last path segment would match a local alternate name, and a remote community or feed at
    such an address could not be found at all."""

    def test_another_servers_address_naming_one_of_our_users_is_not_our_user(self, app, db_session):
        instance = _seed()
        local = make_user(instance, 'alice', local=True)
        local.ap_profile_id = 'https://test.piefed.local/u/alice'
        local.alt_user_name = 'alice'
        db.session.commit()

        for spoof in ('https://remote.example/r?to=https://test.piefed.local/u/alice',
                      'https://remote.example/test.piefed.local/u/alice'):
            with patch('app.activitypub.actor_lookup.find_remote_actor', return_value=None):
                assert find_actor_by_url(spoof) is None, spoof

    @pytest.mark.parametrize('segment', ['c', 'f', 'b', 'u'])
    def test_a_remote_actor_whose_address_mentions_ours_is_found(self, app, db_session, segment):
        _seed()
        peer = make_instance('remote.example', software='lemmy')
        url = f'https://remote.example/mirror/test.piefed.local/{segment}/cats'
        community = Community(name='cats', title='cats', instance_id=peer.id, ap_profile_id=url, ap_public_url=url)
        db.session.add(community)
        db.session.commit()

        with patch('app.activitypub.actor_lookup.find_remote_actor', return_value=community) as remote:
            assert find_actor_by_url(url) is community
        remote.assert_called_once_with(url)

    def test_our_own_addresses_are_still_found_here(self, app, db_session):
        instance = _seed()
        local = make_user(instance, 'alice', local=True)
        local.ap_profile_id = 'https://test.piefed.local/u/alice'
        community = make_community('cats', host='test.piefed.local')
        db.session.commit()

        with patch('app.activitypub.actor_lookup.find_remote_actor') as remote:
            assert find_actor_by_url('https://test.piefed.local/u/alice').id == local.id
            assert find_actor_by_url('https://test.piefed.local/c/cats').id == community.id
        remote.assert_not_called()


def test_a_banned_local_user_is_hidden_unless_the_caller_allows_banned(app, db_session):
    instance = _seed()
    local = make_user(instance, 'alice', local=True)
    local.ap_profile_id = 'https://test.piefed.local/u/alice'
    local.banned = True
    db.session.commit()

    assert find_local_user(local.ap_profile_id) is None
    assert find_local_user(local.ap_profile_id, allow_banned=True).id == local.id


@pytest.mark.parametrize('path, kind', [
    ('/u/', 'user'),
    ('/c/', 'community'),
    ('/m/', 'community'),
    ('/f/', 'feed'),
])
def test_the_url_shape_picks_the_table_to_look_in(app, db_session, path, kind):
    """Each row builds only the actor its URL shape names."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    url = f'https://remote.example{path}thing'
    if kind == 'user':
        actor = make_user(peer, 'thing', local=False)
        actor.ap_profile_id = url
    elif kind == 'community':
        actor = Community(name='thing', title='thing', instance_id=peer.id,
                          ap_profile_id=url, ap_public_url=url)
        db.session.add(actor)
    else:
        actor = Feed(user_id=1, name='thing', title='thing', machine_name='thing',
                     instance_id=peer.id, ap_profile_id=url, ap_public_url=url)
        db.session.add(actor)
    db.session.commit()

    found = find_remote_actor(url)

    assert found is not None
    assert found.ap_profile_id == url


def test_a_post_url_is_not_read_as_a_community(app, db_session):
    """A post URL carries both /c/ and /p/."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    community = Community(name='news', title='news', instance_id=peer.id,
                          ap_profile_id='https://remote.example/c/news',
                          ap_public_url='https://remote.example/c/news')
    db.session.add(community)
    db.session.commit()

    assert find_remote_actor('https://remote.example/c/news/p/12') is None


def test_an_unrecognised_url_shape_falls_back_through_every_table(app, db_session):
    """The fallback tries user, community, then feed, so this feed is found last."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    url = 'https://remote.example/actors/news'
    feed = Feed(user_id=1, name='news', title='news', machine_name='news',
                instance_id=peer.id, ap_profile_id=url, ap_public_url=url)
    db.session.add(feed)
    db.session.commit()

    found = find_remote_actor(url)

    assert isinstance(found, Feed)
    assert found.ap_profile_id == url


def test_a_banned_remote_community_is_not_returned(app, db_session):
    """`Community.ap_profile_id` is unique, so there is no unbanned copy to fall back to."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    url = 'https://remote.example/c/banned'
    community = Community(name='banned', title='banned', instance_id=peer.id,
                          banned=True, ap_profile_id=url, ap_public_url=url)
    db.session.add(community)
    db.session.commit()

    assert find_remote_actor(url) is None
    assert find_remote_actor('https://remote.example/actors/banned') is None


def _fetch(responses, **kwargs):
    """Run the fetch with get_request and the sleep doubled. `retry=True` unless a test says otherwise, as the
    housekeeping Celery tasks call it."""
    kwargs.setdefault('retry', True)
    with patch('app.activitypub.actor.get_request', side_effect=responses) as request:
        with patch('app.activitypub.actor.time.sleep') as slept:
            result = fetch_remote_actor_data('https://remote.example/u/alice', **kwargs)
    return result, request, slept


def test_a_two_hundred_gives_back_the_actor_json(app, db_session):
    _seed()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    response = _Resp(payload=actor)

    result, request, slept = _fetch([response])

    assert result == actor
    assert response.closed is True
    assert slept.call_count == 0


def test_a_two_hundred_that_is_not_json_gives_nothing(app, db_session):
    """A misconfigured peer may answer an HTML error page with a 200."""
    _seed()
    response = _Resp(raises=ValueError('not json'))

    result, request, slept = _fetch([response])

    assert result is None
    assert response.closed is True


def test_a_four_oh_one_is_retried_with_the_servers_own_signature(app, db_session):
    """Authorized fetch: a peer that refuses anonymous reads is asked again with this server's key."""
    _seed()
    give_site_a_key()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    signed = _Resp(payload=actor)

    with patch('app.activitypub.actor.get_request', return_value=_Resp(status_code=401)):
        with patch('app.activitypub.actor.signed_get_request', return_value=signed) as signer:
            result = fetch_remote_actor_data('https://remote.example/u/alice')

    assert result == actor
    assert signed.closed is True
    assert signer.call_args.args[0] == 'https://remote.example/u/alice'
    assert signer.call_args.args[2].endswith('/actor#main-key')


def test_a_signed_retry_that_returns_junk_gives_nothing(app, db_session):
    _seed()
    give_site_a_key()
    signed = _Resp(raises=ValueError('not json'))

    with patch('app.activitypub.actor.get_request', return_value=_Resp(status_code=401)):
        with patch('app.activitypub.actor.signed_get_request', return_value=signed):
            assert fetch_remote_actor_data('https://remote.example/u/alice') is None

    assert signed.closed is True


def test_a_signed_retry_that_raises_gives_nothing(app, db_session):
    """The signer itself fails, as it does when the site has no key."""
    _seed()

    with patch('app.activitypub.actor.get_request', return_value=_Resp(status_code=401)):
        with patch('app.activitypub.actor.signed_get_request',
                   side_effect=RuntimeError('no key')):
            assert fetch_remote_actor_data('https://remote.example/u/alice') is None


@pytest.mark.parametrize('status', [429, 502, 503, 504])
def test_an_overloaded_peer_is_retried_once_and_then_given_up_on(app, db_session, status):
    """Both responses are consumed, so the second answer is a new request and not the first one reused."""
    _seed()
    first, second = _Resp(status_code=status), _Resp(status_code=status)

    result, request, slept = _fetch([first, second])

    assert result is None
    assert request.call_count == 2
    assert slept.call_count == 1
    assert first.closed is True and second.closed is True


def test_a_retry_that_succeeds_returns_the_second_answer(app, db_session):
    _seed()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}

    result, request, slept = _fetch([_Resp(status_code=503), _Resp(payload=actor)])

    assert result == actor
    assert request.call_count == 2


def test_an_unretryable_status_is_given_up_on_at_once(app, db_session):
    """The second response is supplied so that a retry would show."""
    _seed()

    result, request, slept = _fetch([_Resp(status_code=404), _Resp(payload={'type': 'Person'})])

    assert result is None
    assert request.call_count == 1


@pytest.mark.parametrize('error', ['ReadTimeout', 'ConnectTimeout', 'WriteTimeout',
                                   'ReadError', 'RemoteProtocolError'])
def test_a_timeout_is_retried(app, db_session, error):
    import httpx
    _seed()
    failure = getattr(httpx, error)('overloaded')
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}

    result, request, slept = _fetch([failure, _Resp(payload=actor)])

    assert result == actor
    assert request.call_count == 2
    assert slept.call_count == 1


def test_a_timeout_on_the_last_attempt_gives_nothing(app, db_session):
    import httpx
    _seed()

    result, request, slept = _fetch([httpx.ReadTimeout('slow'), httpx.ReadTimeout('slow')])

    assert result is None
    assert request.call_count == 2


def test_a_dns_failure_is_not_retried(app, db_session):
    """An unreachable host or a bad certificate will not get better in a few seconds."""
    import httpx
    _seed()

    result, request, slept = _fetch([httpx.ConnectError('no such host'),
                                     _Resp(payload={'type': 'Person'})])

    assert result is None
    assert request.call_count == 1
    assert slept.call_count == 0


def test_by_default_an_overloaded_peer_is_not_retried(app, db_session):
    """The inbox and web requests must not sleep, so only a caller that passes retry=True retries."""
    _seed()

    result, request, slept = _fetch([_Resp(status_code=503), _Resp(payload={'type': 'Person'})],
                                    retry=False)

    assert result is None
    assert request.call_count == 1
    assert slept.call_count == 0


def test_a_caller_may_ask_for_no_retries_at_all(app, db_session):
    """retry_count=0 makes one attempt, even with retry=True."""
    _seed()

    result, request, slept = _fetch([_Resp(status_code=503)], retry_count=0)

    assert result is None
    assert request.call_count == 1
    assert slept.call_count == 0


def test_a_stale_remote_actor_is_refreshed(app, db_session):
    from app.utils import utcnow
    from datetime import timedelta
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.ap_fetched_at = utcnow() - timedelta(days=2)
    db.session.commit()

    with patch('app.activitypub.actor.refresh_user_profile') as refresh:
        schedule_actor_refresh(actor)

    assert refresh.call_count == 1
    assert refresh.call_args.args[0] == actor.id


def test_a_refresh_already_running_is_not_started_again(app, db_session):
    """The suite runs with NullCache, where the flag is never kept, so the module's cache is patched to make it visible.
    The write is asserted too: a guard that reads a flag nothing sets would never stop anything."""
    from app.utils import utcnow
    from datetime import timedelta
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.ap_fetched_at = utcnow() - timedelta(days=2)
    db.session.commit()

    with patch('app.activitypub.actor.cache') as cache_double:
        cache_double.get.return_value = True
        with patch('app.activitypub.actor.refresh_user_profile') as refresh:
            schedule_actor_refresh(actor)
        assert refresh.call_count == 0
        assert cache_double.set.call_count == 0

        cache_double.get.return_value = None
        with patch('app.activitypub.actor.refresh_user_profile') as refresh:
            schedule_actor_refresh(actor)
        assert refresh.call_count == 1
        assert cache_double.set.call_args.args[0] == f'refreshing_{actor.id}'
        assert cache_double.set.call_args.kwargs['timeout'] == 300


def test_a_freshly_fetched_actor_is_not_refreshed_unless_overridden(app, db_session):
    from app.utils import utcnow
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.ap_fetched_at = utcnow()
    db.session.commit()

    with patch('app.activitypub.actor.refresh_user_profile') as refresh:
        schedule_actor_refresh(actor)
        assert refresh.call_count == 0
        schedule_actor_refresh(actor, override=True)
        assert refresh.call_count == 1


def test_an_actor_never_fetched_is_refreshed(app, db_session):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.ap_fetched_at = None
    db.session.commit()

    with patch('app.activitypub.actor.refresh_user_profile') as refresh:
        schedule_actor_refresh(actor)

    assert refresh.call_count == 1


def test_a_local_actor_is_never_refreshed(app, db_session):
    instance = _seed()
    actor = make_user(instance, 'alice', local=True)
    actor.ap_fetched_at = None
    db.session.commit()

    with patch('app.activitypub.actor.refresh_user_profile') as refresh:
        schedule_actor_refresh(actor)

    assert refresh.call_count == 0


@pytest.mark.parametrize('kind', ['community', 'feed'])
def test_each_kind_of_actor_goes_to_its_own_refresher(app, db_session, kind):
    """The refreshers of the other kinds must not run."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    # ap_id is what makes a Community or a Feed remote: with None, is_local() is True and it is never refreshed.
    if kind == 'community':
        actor = Community(name='news', title='news', instance_id=peer.id,
                          ap_id='news@remote.example',
                          ap_profile_id='https://remote.example/c/news',
                          ap_public_url='https://remote.example/c/news')
    else:
        actor = Feed(user_id=1, name='news', title='news', machine_name='news',
                     instance_id=peer.id, ap_id='news@remote.example',
                     ap_profile_id='https://remote.example/f/news',
                     ap_public_url='https://remote.example/f/news')
    actor.ap_fetched_at = None
    db.session.add(actor)
    db.session.commit()

    with patch('app.activitypub.actor.refresh_user_profile') as user_refresh, \
         patch('app.activitypub.actor.refresh_community_profile') as community_refresh, \
         patch('app.activitypub.actor.refresh_feed_profile') as feed_refresh:
        schedule_actor_refresh(actor)

    assert user_refresh.call_count == 0
    assert community_refresh.call_count == (1 if kind == 'community' else 0)
    assert feed_refresh.call_count == (0 if kind == 'community' else 1)


def test_a_url_is_fetched_directly_and_a_handle_through_webfinger(app, db_session):
    """A URL has a host to fetch from; a handle does not."""
    _seed()
    actor_json = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    model = object()

    with patch('app.activitypub.actor.fetch_remote_actor_data', return_value=actor_json) as direct, \
         patch('app.activitypub.actor.fetch_actor_from_webfinger') as webfinger, \
         patch('app.activitypub.actor.actor_json_to_model', return_value=model):
        assert create_actor_from_remote('https://remote.example/u/alice') is model
    assert direct.call_count == 1 and webfinger.call_count == 0

    with patch('app.activitypub.actor.fetch_remote_actor_data') as direct, \
         patch('app.activitypub.actor.fetch_actor_from_webfinger', return_value=actor_json) as webfinger, \
         patch('app.activitypub.actor.actor_json_to_model', return_value=model):
        assert create_actor_from_remote('alice@remote.example') is model
    assert direct.call_count == 0 and webfinger.call_count == 1
    assert webfinger.call_args.args == ('alice', 'remote.example')


def test_the_retry_choice_is_handed_to_whichever_fetch_runs(app, db_session):
    """The default is no retry, for the direct fetch and for webfinger alike."""
    _seed()

    for kwargs, expected in (({}, False), ({'retry': True}, True)):
        with patch('app.activitypub.actor.fetch_remote_actor_data', return_value=None) as direct, \
             patch('app.activitypub.actor.fetch_actor_from_webfinger', return_value=None) as webfinger:
            create_actor_from_remote('https://remote.example/u/alice', **kwargs)
            create_actor_from_remote('alice@remote.example', **kwargs)
        assert direct.call_args.kwargs == {'retry': expected}
        assert webfinger.call_args.kwargs == {'retry': expected}


def test_find_actor_or_create_passes_its_retry_choice_to_the_creator(app, db_session):
    """The default is no retry; only the housekeeping Celery tasks ask for one."""
    from app.activitypub.util import find_actor_or_create
    _seed()

    for kwargs, expected in (({}, False), ({'retry': True}, True)):
        with patch('app.activitypub.actor.create_actor_from_remote', return_value=None) as create:
            find_actor_or_create('https://remote.example/u/alice', **kwargs)
        assert create.call_args.kwargs['retry'] is expected


def test_only_the_housekeeping_celery_tasks_ask_for_a_retry(app, db_session):
    """Inbox processing and web requests never sleep and retry; the housekeeping tasks do. Read from the source, because
    driving each task to its lookups would test its plumbing instead."""
    import ast
    from pathlib import Path
    retrying = {'import_settings_task', 'retrieve_mods_and_backfill',
                'refresh_community_profile_task', 'refresh_feed_profile_task',
                'new_instance_profile_task', 'monitor_healthy_instances'}
    seen = {}
    for path, _source, tree in app_trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and ast.unparse(call.func).endswith(
                        ('find_actor_or_create', 'find_actor_or_create_cached')):
                    asks = any(k.arg == 'retry' for k in call.keywords)
                    seen.setdefault(node.name, set()).add(asks)
    assert {name for name, asks in seen.items() if True in asks} == retrying
    assert all(seen[name] == {True} for name in retrying)


def test_a_bare_name_is_never_looked_up_by_webfinger(app, db_session):
    """normalise_actor_string returns ('', '') for a string with no '@', and
    the guard on that empty address is what stops a webfinger request to a
    server named ''.
    """
    _seed()

    with patch('app.activitypub.actor.fetch_actor_from_webfinger') as webfinger:
        assert create_actor_from_remote('alice') is None

    assert webfinger.call_count == 0


def test_a_fetch_that_finds_nothing_creates_nothing(app, db_session):
    _seed()

    with patch('app.activitypub.actor.fetch_remote_actor_data', return_value=None), \
         patch('app.activitypub.actor.actor_json_to_model') as model:
        assert create_actor_from_remote('https://remote.example/u/alice') is None

    assert model.call_count == 0


@pytest.mark.parametrize('flag, wrong_kind', [
    ('community_only', 'user'),
    ('feed_only', 'user'),
])
def test_the_wrong_kind_of_actor_is_discarded(app, db_session, flag, wrong_kind):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    model = make_user(peer, 'alice', local=False)

    with patch('app.activitypub.actor.fetch_remote_actor_data', return_value={'type': 'Person'}), \
         patch('app.activitypub.actor.actor_json_to_model', return_value=model):
        assert create_actor_from_remote('https://remote.example/u/alice', **{flag: True}) is None


def test_creating_a_bot_clears_the_low_value_reposters_cache(app, db_session):
    """The cache is cleared for bots only."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    bot = make_user(peer, 'botty', local=False)
    bot.bot = True
    human = make_user(peer, 'human', local=False)
    db.session.commit()

    with patch('app.activitypub.actor.fetch_remote_actor_data', return_value={'type': 'Person'}), \
         patch('app.activitypub.actor.cache.delete_memoized') as cleared:
        with patch('app.activitypub.actor.actor_json_to_model', return_value=bot):
            create_actor_from_remote('https://remote.example/u/botty')
        assert cleared.call_count == 1
        with patch('app.activitypub.actor.actor_json_to_model', return_value=human):
            create_actor_from_remote('https://remote.example/u/human')
        assert cleared.call_count == 1


def test_a_banned_community_found_by_the_fallback_is_not_returned_either(app, db_session):
    """The fallback has its own banned check, reached by a URL with no /c/ marker."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    url = 'https://remote.example/actors/banned'
    community = Community(name='banned', title='banned', instance_id=peer.id,
                          banned=True, ap_id='banned@remote.example',
                          ap_profile_id=url, ap_public_url=url)
    db.session.add(community)
    db.session.commit()

    assert find_remote_actor(url) is None


def test_a_remote_actor_is_returned_when_it_validates(app, db_session):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)

    with app.test_request_context('/'):
        assert find_actor_by_url(actor.ap_profile_id).id == actor.id


def test_a_remote_actor_that_fails_validation_is_FALSE_not_None(app, db_session):
    """None means not found and False means found and refused, so the assertion is by identity."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    actor.banned = True
    db.session.commit()

    with app.test_request_context('/'):
        result = find_actor_by_url(actor.ap_profile_id)

    assert result is False


@pytest.mark.parametrize('flag', ['community_only', 'feed_only'])
def test_a_remote_actor_of_the_wrong_kind_is_none(app, db_session, flag):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)

    with app.test_request_context('/'):
        assert find_actor_by_url(actor.ap_profile_id, **{flag: True}) is None


def test_a_remote_url_that_matches_nothing_falls_through_to_the_handle_lookup(app, db_session):
    """A URL that contains '@' also reaches the ap_id lookup, which handles use."""
    _seed()

    with app.test_request_context('/'):
        assert find_actor_by_url('https://remote.example/users/@nobody') is None


def test_a_handle_is_looked_up_by_ap_id(app, db_session):
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)

    with app.test_request_context('/'):
        assert find_actor_by_url('alice@remote.example').id == actor.id


def test_a_bare_name_finds_a_local_user_by_user_name(app, db_session):
    """A bare name is a local username: a remote user of the same name must not answer it."""
    instance = _seed()
    local = make_user(instance, 'alice', local=True)
    peer = make_instance('remote.example', software='lemmy')
    make_user(peer, 'alice', local=False)

    with app.test_request_context('/'):
        found = find_actor_by_url('alice')

    assert found.id == local.id


def test_a_bare_name_falls_back_to_the_published_profile_url(app, db_session):
    """The user_name does not match, but the published profile URL ends in the name."""
    instance = _seed()
    local = make_user(instance, 'renamed', local=True)
    local.ap_profile_id = 'https://test.piefed.local/u/alice'
    db.session.commit()

    with app.test_request_context('/'):
        found = find_actor_by_url('alice')

    assert found.id == local.id


def test_a_bare_name_that_matches_nothing_is_none(app, db_session):
    _seed()

    with app.test_request_context('/'):
        assert find_actor_by_url('nobody') is None


def _webfinger_fetch(responses, retry=True):
    """`retry=True` by default, as in `_fetch`."""
    with patch('app.activitypub.actor.get_request', side_effect=responses) as request:
        with patch('app.activitypub.actor.time.sleep') as slept:
            result = fetch_actor_from_webfinger('alice', 'remote.example', retry=retry)
    return result, request, slept


def test_by_default_a_failed_webfinger_request_is_not_retried(app, db_session):
    """Neither the webfinger request nor the actor fetch it leads to."""
    import httpx
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]

    result, request, slept = _webfinger_fetch([httpx.ConnectError('refused'), _webfinger(links)],
                                              retry=False)
    assert result is None
    assert request.call_count == 1
    assert slept.call_count == 0

    result, request, slept = _webfinger_fetch([_webfinger(links), httpx.ConnectError('refused'),
                                               _Resp(payload={'type': 'Person'})], retry=False)
    assert result is None
    assert request.call_count == 2
    assert slept.call_count == 0


def test_a_webfinger_lookup_returns_the_actor_it_points_at(app, db_session):
    _seed()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]
    webfinger, actor_response = _webfinger(links), _Resp(payload=actor)

    result, request, slept = _webfinger_fetch([webfinger, actor_response])

    assert result == actor
    assert webfinger.closed is True and actor_response.closed is True
    assert request.call_args_list[0].args[0] == 'https://remote.example/.well-known/webfinger'
    assert request.call_args_list[0].kwargs['params'] == {'resource': 'acct:alice@remote.example'}
    assert request.call_args_list[1].kwargs['headers'] == {'Accept': AP_FETCH_ACCEPT}


def test_a_link_advertising_its_own_type_is_asked_for_that_type(app, db_session):
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice',
              'type': 'application/ld+json'}]

    result, request, slept = _webfinger_fetch([_webfinger(links), _Resp(payload={'x': 1})])

    assert request.call_args_list[1].kwargs['headers'] == {'Accept': 'application/ld+json'}


def test_a_link_that_is_not_self_is_ignored(app, db_session):
    """A webfinger reply carries several links; only `rel: self` is the actor."""
    _seed()
    links = [{'rel': 'http://webfinger.net/rel/profile-page',
              'href': 'https://remote.example/@alice'}]

    result, request, slept = _webfinger_fetch([_webfinger(links)])

    assert result is None
    assert request.call_count == 1


def test_a_webfinger_request_that_fails_is_tried_once_more(app, db_session):
    import httpx
    _seed()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]

    result, request, slept = _webfinger_fetch([httpx.ConnectError('refused'),
                                               _webfinger(links), _Resp(payload=actor)])

    assert result == actor
    assert slept.call_count == 1


def test_a_webfinger_request_that_fails_twice_gives_nothing(app, db_session):
    import httpx
    _seed()

    result, request, slept = _webfinger_fetch([httpx.ConnectError('refused'),
                                               httpx.ConnectError('refused')])

    assert result is None
    assert request.call_count == 2


def test_an_actor_fetch_that_fails_is_tried_once_more(app, db_session):
    import httpx
    _seed()
    actor = {'type': 'Person', 'id': 'https://remote.example/u/alice'}
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]

    result, request, slept = _webfinger_fetch([_webfinger(links),
                                               httpx.ConnectError('refused'),
                                               _Resp(payload=actor)])

    assert result == actor
    assert slept.call_count == 1


def test_an_actor_fetch_that_fails_twice_gives_nothing(app, db_session):
    import httpx
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]

    result, request, slept = _webfinger_fetch([_webfinger(links),
                                               httpx.ConnectError('refused'),
                                               httpx.ConnectError('refused')])

    assert result is None


def test_an_actor_document_that_is_not_json_gives_nothing(app, db_session):
    """The response must still be closed."""
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]
    actor_response = _Resp(raises=ValueError('not json'))

    result, request, slept = _webfinger_fetch([_webfinger(links), actor_response])

    assert result is None
    assert actor_response.closed is True


def test_an_actor_document_with_a_bad_status_gives_nothing(app, db_session):
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]

    result, request, slept = _webfinger_fetch([_webfinger(links), _Resp(status_code=404)])

    assert result is None


def test_a_webfinger_reply_with_no_links_at_all_gives_nothing(app, db_session):
    """A malformed answer from a peer is a not-found, not a KeyError."""
    _seed()

    result, request, slept = _webfinger_fetch([_Resp(payload={})])

    assert result is None


def test_the_fetch_loop_answers_none_when_it_is_asked_for_no_attempts(app, db_session):
    """Only a negative count makes no attempts, and no caller passes one: this documents the line after the loop."""
    _seed()

    with patch('app.activitypub.actor.get_request') as request:
        assert fetch_remote_actor_data('https://remote.example/u/alice', retry=True,
                                       retry_count=-1) is None

    assert request.call_count == 0


def test_a_local_user_url_is_answered_from_the_local_table(app, db_session):
    """`allow_banned` is handed on to find_local_user, which the banned rows prove."""
    instance = _seed()
    local = make_user(instance, 'alice', local=True)
    local.ap_profile_id = 'https://test.piefed.local/u/alice'
    db.session.commit()

    with app.test_request_context('/'):
        assert find_actor_by_url(local.ap_profile_id).id == local.id
        assert find_actor_by_url(local.ap_profile_id, community_only=True) is None
        assert find_actor_by_url(local.ap_profile_id, feed_only=True) is None

        local.banned = True
        db.session.commit()
        assert find_actor_by_url(local.ap_profile_id) is None
        assert find_actor_by_url(local.ap_profile_id, allow_banned=True).id == local.id


def test_a_local_url_naming_nobody_is_none(app, db_session):
    _seed()

    with app.test_request_context('/'):
        assert find_actor_by_url('https://test.piefed.local/u/nobody') is None


@pytest.mark.parametrize('url', [
    'https://remote.example/u/ghost',
    'https://remote.example/c/ghost',
    'https://remote.example/f/ghost',
])
def test_a_fast_path_that_finds_nothing_falls_through_to_the_others(app, db_session, url):
    """The actor is in a table that the URL's shape does not name, so only the fallback can find it."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    if '/u/' in url:
        # A community at a /u/ URL: the user table has no row for it, so the fallback answers.
        actor = Community(name='ghost', title='ghost', instance_id=peer.id,
                          ap_id='ghost@remote.example', ap_profile_id=url,
                          ap_public_url=url)
        db.session.add(actor)
    else:
        actor = make_user(peer, 'ghost', local=False)
        actor.ap_profile_id = url
    db.session.commit()

    found = find_remote_actor(url)

    assert found is not None
    assert found.id == actor.id


def test_an_actor_of_no_known_kind_is_not_refreshed(app, db_session):
    """Every real actor is a User, Community or Feed, so this takes a double."""
    from unittest.mock import MagicMock
    _seed()
    stranger = MagicMock()
    stranger.is_local.return_value = False
    stranger.ap_fetched_at = None
    stranger.id = 99

    with patch('app.activitypub.actor.refresh_user_profile') as user_refresh, \
         patch('app.activitypub.actor.refresh_community_profile') as community_refresh, \
         patch('app.activitypub.actor.refresh_feed_profile') as feed_refresh:
        schedule_actor_refresh(stranger)

    assert user_refresh.call_count == 0
    assert community_refresh.call_count == 0
    assert feed_refresh.call_count == 0


def test_the_unbanned_copy_lookup_can_never_find_anything(app, db_session):
    """The unique index on `Community.ap_profile_id` refuses a second row, so find_remote_actor need not look for an
    unbanned copy of a banned community."""
    from sqlalchemy.exc import IntegrityError
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    url = 'https://remote.example/c/dupe'
    banned = Community(name='dupe', title='dupe', instance_id=peer.id, banned=True,
                       ap_id='dupe@remote.example', ap_profile_id=url, ap_public_url=url)
    db.session.add(banned)
    db.session.commit()

    second = Community(name='dupe2', title='dupe2', instance_id=peer.id, banned=False,
                       ap_id='dupe2@remote.example', ap_profile_id=url,
                       ap_public_url=url + '2')
    db.session.add(second)
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()

    assert find_remote_actor(url) is None


def test_a_url_with_a_refused_netloc_does_not_get_a_host_from_its_at_sign(app, db_session):
    """Read as a handle, everything before the '@' would be the name and `evil.example` the server, so an actor id with
    a broken host would be validated against an instance that never served it."""
    _seed()
    make_instance('evil.example', software='lemmy')

    with app.test_request_context('/'):
        assert validate_remote_actor('https://[oops/u/alice@evil.example') is False


def test_a_webfinger_reply_with_the_wrong_content_type_is_not_read(app, db_session):
    """The reply carries usable links, so following them would show."""
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]
    response = _Resp(payload={'links': links}, content_type='text/html')

    result, request, slept = _webfinger_fetch([response])

    assert result is None
    assert request.call_count == 1


def test_a_webfinger_reply_with_a_bad_status_is_not_read(app, db_session):
    """The reply carries usable links, so following them would show."""
    _seed()
    links = [{'rel': 'self', 'href': 'https://remote.example/u/alice'}]
    response = _Resp(status_code=404, payload={'links': links})

    result, request, slept = _webfinger_fetch([response])

    assert result is None
    assert request.call_count == 1


def test_a_plain_http_address_is_fetched_directly_too(app, db_session):
    """On the webfinger path a plain-http address would be read as a handle."""
    _seed()
    model = object()

    with patch('app.activitypub.actor.fetch_remote_actor_data', return_value={'type': 'Person'}) as direct, \
         patch('app.activitypub.actor.fetch_actor_from_webfinger') as webfinger, \
         patch('app.activitypub.actor.actor_json_to_model', return_value=model):
        assert create_actor_from_remote('http://remote.example/u/alice') is model

    assert direct.call_count == 1
    assert webfinger.call_count == 0


def test_a_url_in_capitals_finds_the_same_actor(app, db_session):
    """Peers and users send mixed case; the stored values are lower case."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    actor = make_user(peer, 'alice', local=False)
    # make_user publishes /users/<name>; the lookup under test is the /u/ one
    actor.ap_profile_id = 'https://remote.example/u/alice'
    db.session.commit()

    with app.test_request_context('/'):
        assert find_actor_by_url('  HTTPS://REMOTE.EXAMPLE/U/ALICE  ').id == actor.id


def test_the_empty_host_guard_is_defence_in_depth_rather_than_the_refusal(app, db_session):
    """validate_remote_actor's `if not server` cannot be seen on its own, because the instance gate below it also
    refuses an empty host, whether by ban list or by allowlist. This pins that the gate does."""
    from app.utils import instance_allowed, instance_banned
    _seed()

    with app.test_request_context('/'):
        assert instance_banned('') is True
        assert instance_banned(None) is True
        assert instance_allowed('') is False
        assert validate_remote_actor('https://[oops/u/alice') is False


@pytest.mark.parametrize('url, kind', [
    ('https://remote.example/u/alice', 'user'),
    ('https://remote.example/c/news', 'community'),
    ('https://remote.example/f/feed', 'feed'),
])
def test_the_url_shape_fast_paths_change_nothing_but_the_query_order(app, db_session, url, kind):
    """The /u/, /c/ and /f/ tests only save queries: the fallback repeats every one of them. The actor is stored at a
    URL whose marker may name a different table, and is found all the same."""
    _seed()
    peer = make_instance('remote.example', software='lemmy')
    # Always a Feed, whatever the URL's marker says.
    feed = Feed(user_id=1, name='thing', title='thing', machine_name='thing',
                instance_id=peer.id, ap_id='thing@remote.example',
                ap_profile_id=url, ap_public_url=url)
    db.session.add(feed)
    db.session.commit()

    found = find_remote_actor(url)

    assert isinstance(found, Feed)
    assert found.id == feed.id
