"""actor_json_to_model's `Feed` branch, which turns a peer's actor document into a Feed row. The other branches are in
tests/test_ap_actor_json_person.py and tests/test_ap_actor_json_group.py.

Before it builds the row the branch fetches two collections, the owners and the feed's own /following, so a test that
expects a Feed registers both. http_mock fails a test whose registered route is never called, and one that requests an
unregistered url: a refusal test that registers fewer routes thereby proves how early the refusal comes. Peer instances
and actors are made beforehand, fresh enough that nothing else is fetched."""
from datetime import datetime

import httpx
import pytest

from app import db
from app.activitypub import util as activitypub_util
from app.activitypub.util import actor_json_to_model
from app.models import Community, Feed, FeedItem, FeedMember, File, User, utcnow
from tests.factories import make_user, peer_actor_json, peer_instance

PEER = 'peer.example'
FEED = 'news'


def _feed_id(name=FEED):
    return f'https://{PEER}/f/{name}'


def _owners_url(name=FEED):
    """The owners collection that these tests point attributedTo or moderators at."""
    return f'{_feed_id(name)}/moderators'


def _following_url(name=FEED):
    return f'{_feed_id(name)}/following'


def _feed(name=FEED, **kwargs):
    """A Feed document with only the keys the branch always reads. It has no attributedTo, which TestOwnersUrl needs."""
    return peer_actor_json('Feed', name=name, server=PEER, **kwargs)


def _owned_feed(name=FEED, fields=None, omit=()):
    """_feed with an attributedTo that names the owners collection, as most tests want."""
    merged = {'attributedTo': _owners_url(name)}
    if fields:
        merged.update(fields)
    return _feed(name=name, fields=merged, omit=omit)


def _owner(instance, name='feedowner'):
    """A remote User that find_actor_or_create resolves without HTTP: ap_profile_id has the /u/ path it looks for, and a
    recent ap_fetched_at prevents a refresh."""
    user = make_user(instance, name)
    user.ap_profile_id = f'https://{PEER}/u/{name}'
    user.ap_public_url = user.ap_profile_id
    user.ap_fetched_at = utcnow()
    db.session.commit()
    return user


def _remote_community(instance, name='memes'):
    """A remote Community that find_actor_or_create resolves without HTTP, for the /following collection."""
    community = Community(name=name, title=name, instance_id=instance.id,
                          ap_domain=PEER,
                          ap_profile_id=f'https://{PEER}/c/{name}',
                          ap_public_url=f'https://{PEER}/c/{name}',
                          ap_fetched_at=utcnow(),
                          subscriptions_count=0, local_only=False, nsfw=False)
    db.session.add(community)
    db.session.commit()
    return community


def _child_feed(instance, name='childfeed'):
    """A Feed that the childFeeds loop resolves without HTTP, as search_for_feed looks for its ap_id before it uses
    webfinger.

    Returns the id, not the object: populate_child_feed's worker removes the session, which detaches everything held."""
    child = Feed(name=name, title='Child', instance_id=instance.id,
                 ap_id=f'{name}@{PEER}', ap_domain=PEER,
                 ap_profile_id=f'https://{PEER}/f/{name}',
                 ap_public_url=f'https://{PEER}/f/{name}',
                 ap_fetched_at=utcnow())
    db.session.add(child)
    db.session.commit()
    return child.id


def _single_character_feed(instance, character):
    """A decoy Feed with the ap_id that `character` would resolve to if a childFeeds string were read one character at a
    time.

    It makes such a mistake visible as a changed row. Without it the lookup would go on to webfinger, which sleeps for
    seconds between attempts."""
    decoy = Feed(name='decoy', title='Decoy', instance_id=instance.id,
                 ap_id=f'{character}@', ap_domain=PEER,
                 ap_profile_id=f'https://{PEER}/f/decoy',
                 ap_public_url=f'https://{PEER}/f/decoy',
                 ap_fetched_at=utcnow())
    db.session.add(decoy)
    db.session.commit()
    return decoy.id


def _register_owners(http_mock, urls, name=FEED, status=200):
    """Serve the owners collection. A failing status has a plain-text body on purpose: an empty collection there would
    hide a missing status check."""
    if status == 200:
        http_mock.get(_owners_url(name)).respond(200, json={'orderedItems': list(urls)})
    else:
        http_mock.get(_owners_url(name)).respond(status, text='not a collection')


def _register_following(http_mock, urls=(), name=FEED, status=200):
    """Serve the feed's /following collection, with plain text on a failing status as in _register_owners."""
    if status == 200:
        http_mock.get(_following_url(name)).respond(200, json={'items': list(urls)})
    else:
        http_mock.get(_following_url(name)).respond(status, text='not a collection')


def _peer_with_one_owner(http_mock, name=FEED, following=()):
    """What an ordinary creating test needs: the peer's instance, one owner, and both collections. Returns the owner."""
    instance = peer_instance(PEER)
    owner = _owner(instance)
    _register_owners(http_mock, [owner.ap_profile_id], name=name)
    _register_following(http_mock, following, name=name)
    return owner


class TestFeedDispatch:
    """Which documents reach the Feed branch."""

    def test_feed_document_creates_a_feed(self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock)

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert isinstance(feed, Feed)
        assert feed.name == FEED
        assert feed.machine_name == FEED
        assert feed.title == 'News'
        assert feed.user_id == owner.id
        assert feed.ap_id == f'news@{PEER}'
        assert feed.ap_domain == PEER
        assert feed.ap_profile_id == _feed_id()
        assert feed.ap_public_url == _feed_id()
        assert feed.ap_inbox_url == f'{_feed_id()}/inbox'
        assert feed.ap_outbox_url == f'{_feed_id()}/outbox'
        assert feed.ap_moderators_url == _owners_url()
        assert feed.ap_fetched_at is not None
        assert feed.instance_id == instance.id
        assert feed.public is True
        assert feed.num_communities == 0
        assert feed.public_key.startswith('-----BEGIN PUBLIC KEY-----')
        assert db.session.query(Feed).count() == 1

    def test_unrecognised_actor_type_returns_none(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json('Organization', name=FEED, server=PEER)
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0
        assert db.session.query(Community).count() == 0
        assert db.session.query(User).count() == 0


class TestExistingFeed:
    """A feed already stored is returned before anything is fetched or read.

    Calling twice with the same document does not prove that: without the early return, the insert would fail as a
    duplicate and its handler would return the same row. The other two tests therefore leave out keys that a rebuild
    needs."""

    def test_a_second_call_with_the_same_document_returns_the_same_row(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed()
        first = actor_json_to_model(document, '~news', PEER)
        second = actor_json_to_model(document, '~news', PEER)
        assert second.id == first.id
        assert db.session.query(Feed).count() == 1

    def test_existing_feed_is_returned_before_any_other_key_is_read(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        existing = actor_json_to_model(_owned_feed(), '~news', PEER)
        stripped = _owned_feed(omit=('preferredUsername', 'name', 'outbox', 'following'))

        result = actor_json_to_model(stripped, '~news', PEER)

        assert result.id == existing.id
        assert db.session.query(Feed).count() == 1

    def test_lookup_of_an_existing_feed_lowercases_the_id(self, app, db_session, http_mock):
        """Only the path's case is changed: the host is compared by an earlier guard. Without `following` a rebuild
        would be refused, so only a match can return a feed."""
        _peer_with_one_owner(http_mock)
        existing = actor_json_to_model(_owned_feed(), '~news', PEER)
        document = _owned_feed(fields={'id': f'https://{PEER}/f/NEWS'},
                               omit=('following',))

        result = actor_json_to_model(document, '~news', PEER)

        assert result.id == existing.id
        assert db.session.query(Feed).count() == 1


class TestOwnersUrl:
    """Where the owners collection is read from: a string attributedTo, otherwise moderators, otherwise nowhere, which
    refuses the document before anything is fetched."""

    def test_attributed_to_string_is_used(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.ap_moderators_url == _owners_url()

    def test_moderators_is_used_when_there_is_no_attributed_to(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _feed(fields={'moderators': _owners_url()})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.ap_moderators_url == _owners_url()

    def test_moderators_is_used_when_attributed_to_is_not_a_string(
            self, app, db_session, http_mock):
        """A list is the shape Mastodon and its relatives publish."""
        _peer_with_one_owner(http_mock)
        document = _feed(fields={'attributedTo': [{'id': f'https://{PEER}/u/x'}],
                                 'moderators': _owners_url()})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.ap_moderators_url == _owners_url()

    def test_attributed_to_that_is_not_a_string_is_refused(
            self, app, db_session):
        peer_instance(PEER)
        document = _feed(fields={'attributedTo': [{'id': f'https://{PEER}/u/x'}]})
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    @pytest.mark.parametrize('debug', [False, True])
    def test_neither_attributed_to_nor_moderators_is_refused(
            self, app, db_session, monkeypatch, debug):
        """In both DEBUG settings, because get_request itself treats a missing url differently in each."""
        monkeypatch.setitem(app.config, 'DEBUG', debug)
        peer_instance(PEER)
        assert actor_json_to_model(_feed(), '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_null_moderators_is_refused(self, app, db_session):
        peer_instance(PEER)
        document = _feed(fields={'moderators': None})
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_moderators_object_is_read_by_its_id(self, app, db_session, http_mock):
        """ActivityStreams lets an object stand where its URI could, so an embedded collection is fetched by its
        `id`."""
        _peer_with_one_owner(http_mock)
        document = _feed(fields={'moderators': {'type': 'OrderedCollection', 'id': _owners_url()}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.ap_moderators_url == _owners_url()

    @pytest.mark.parametrize('moderators', [{'type': 'OrderedCollection'}, {'id': 42}, '', 7])
    def test_a_moderators_value_with_no_usable_id_is_refused(self, app, db_session, moderators):
        peer_instance(PEER)
        document = _feed(fields={'moderators': moderators})
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0


class TestNsfwAndNsflGuards:
    """A feed marked sensitive or nsfl is refused unless a domain here enables that content. The refusing tests register
    no routes, so the refusal comes before any fetch."""

    def test_sensitive_document_is_rejected_when_nsfw_is_off(
            self, app, db_session, site):
        peer_instance(PEER)
        assert site.enable_nsfw is not True
        document = _owned_feed(fields={'sensitive': True})
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_sensitive_document_is_accepted_when_the_instance_enables_nsfw(
            self, app, db_session, site, http_mock):
        _peer_with_one_owner(http_mock)
        site.enable_nsfw = True
        db.session.commit()
        document = _owned_feed(fields={'sensitive': True})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert feed.nsfw is True

    def test_sensitive_false_is_not_blocked(self, app, db_session, site, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'sensitive': False})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert feed.nsfw is False

    def test_nsfl_document_is_rejected_when_nsfl_is_off(self, app, db_session, site):
        peer_instance(PEER)
        assert site.enable_nsfl is not True
        document = _owned_feed(fields={'nsfl': True})
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_nsfl_document_is_accepted_when_the_instance_enables_nsfl(
            self, app, db_session, site, http_mock):
        """nsfl is read by the guard only and never stored on the Feed, so that a row exists is the evidence."""
        _peer_with_one_owner(http_mock)
        site.enable_nsfl = True
        db.session.commit()
        document = _owned_feed(fields={'nsfl': True})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert feed.nsfl is False
        assert db.session.query(Feed).count() == 1

    def test_nsfl_false_is_not_blocked(self, app, db_session, site, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'nsfl': False})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert db.session.query(Feed).count() == 1


class TestOwnersCollection:
    """The owners collection: the first owner who resolves becomes the feed's user, and each one a FeedMember.

    An entry that does not resolve is skipped, and a collection that leaves no owner refuses the document. The refusal
    tests register no /following route, so the refusal comes before that fetch and nothing is half written. The entry
    that does not resolve is the Public collection's URI, which find_actor_or_create refuses by name, without HTTP."""

    def test_the_first_owner_becomes_the_feeds_user(self, app, db_session, http_mock):
        owner = _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.user_id == owner.id
        members = db.session.query(FeedMember).filter_by(feed_id=feed.id).all()
        assert len(members) == 1
        assert members[0].user_id == owner.id
        assert members[0].is_owner is True

    def test_two_owners_become_two_feed_members(self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        first = _owner(instance, 'firstowner')
        second = _owner(instance, 'secondowner')
        _register_owners(http_mock, [first.ap_profile_id, second.ap_profile_id])
        _register_following(http_mock)

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed.user_id == first.id
        members = db.session.query(FeedMember).filter_by(feed_id=feed.id).all()
        assert sorted(m.user_id for m in members) == sorted([first.id, second.id])
        assert all(m.is_owner is True for m in members)

    def test_an_owner_the_resolver_rejects_is_skipped_and_the_rest_owns_the_feed(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _register_owners(http_mock, ['https://www.w3.org/ns/activitystreams#Public',
                                     owner.ap_profile_id])
        _register_following(http_mock)

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed.user_id == owner.id
        members = db.session.query(FeedMember).filter_by(feed_id=feed.id).all()
        assert [m.user_id for m in members] == [owner.id]

    def test_a_non_200_owners_collection_is_refused(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        _owner(instance)
        _register_owners(http_mock, [], status=404)

        assert actor_json_to_model(_owned_feed(), '~news', PEER) is None
        assert db.session.query(Feed).count() == 0
        assert db.session.query(FeedMember).count() == 0

    def test_an_empty_owners_collection_is_refused(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        _owner(instance)
        _register_owners(http_mock, [])

        assert actor_json_to_model(_owned_feed(), '~news', PEER) is None
        assert db.session.query(Feed).count() == 0
        assert db.session.query(FeedMember).count() == 0

    def test_an_owners_collection_of_only_rejected_entries_is_refused(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        _owner(instance)
        _register_owners(http_mock, ['https://www.w3.org/ns/activitystreams#Public'])

        assert actor_json_to_model(_owned_feed(), '~news', PEER) is None
        assert db.session.query(Feed).count() == 0
        assert db.session.query(FeedMember).count() == 0


class TestFollowingCollection:
    """The feed's /following collection: each community in it becomes a FeedItem and adds one to num_communities."""

    def test_each_followed_community_becomes_a_feed_item(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        first = _remote_community(instance, 'memes')
        second = _remote_community(instance, 'news_comm')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock, [first.ap_profile_id, second.ap_profile_id])

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        items = db.session.query(FeedItem).filter_by(feed_id=feed.id).all()
        assert sorted(i.community_id for i in items) == sorted([first.id, second.id])
        assert feed.num_communities == 2

    def test_an_empty_following_collection_links_nothing(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert db.session.query(FeedItem).count() == 0
        assert feed.num_communities == 0

    def test_a_non_200_following_collection_links_nothing(
            self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _remote_community(instance, 'memes')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock, [], status=410)

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed is not None
        assert db.session.query(FeedItem).count() == 0
        assert feed.num_communities == 0

    def test_a_followed_community_the_resolver_rejects_is_skipped_and_the_rest_link(
            self, app, db_session, http_mock, caplog):
        """The entry that does not resolve is in the middle, so giving up at it, or dropping the whole collection, fails
        too. The skip must be logged with the entry, the feed and the reason, as nothing else records what was
        dropped."""
        instance = peer_instance(PEER)
        owner = _owner(instance)
        first = _remote_community(instance, 'memes')
        second = _remote_community(instance, 'news_comm')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock, [
            first.ap_profile_id,
            'https://www.w3.org/ns/activitystreams#Public',
            second.ap_profile_id,
        ])

        with caplog.at_level('WARNING'):
            feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed is not None
        assert db.session.query(Feed).count() == 1
        items = db.session.query(FeedItem).filter_by(feed_id=feed.id).all()
        assert sorted(i.community_id for i in items) == sorted([first.id, second.id])
        assert feed.num_communities == 2

        skips = [r for r in caplog.records if '/following' in r.getMessage()]
        assert len(skips) == 1
        assert skips[0].levelname == 'WARNING'
        assert 'https://www.w3.org/ns/activitystreams#Public' in skips[0].getMessage()
        assert _feed_id() in skips[0].getMessage()
        assert 'does not resolve to a community' in skips[0].getMessage()


class TestRequiredFieldsMissing:
    """A document without a key the branch needs is refused with None, and nothing is written. The handlers catch
    KeyError only, so other errors still reach the caller."""

    @pytest.mark.parametrize('missing', ['preferredUsername', 'outbox',
                                         'publicKey'])
    def test_a_missing_constructor_key_is_refused(
            self, app, db_session, http_mock, missing):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(omit=(missing,))
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_feed_with_no_name_is_titled_after_its_actor_name(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(omit=('name',))

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed is not None
        assert feed.title == 'news'
        assert feed.name == 'news'

    def test_a_missing_following_is_refused_before_the_following_fetch(
            self, app, db_session, http_mock):
        """Only the owners route is registered, so no /following request was made."""
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        document = _owned_feed(omit=('following',))
        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_public_key_that_is_not_an_object_is_refused(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'publicKey': 'not an object'})

        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_non_key_error_from_the_following_fetch_is_not_swallowed(
            self, app, db_session, http_mock, monkeypatch):
        """A `following` that is not a string makes get_request raise, which the KeyError handler must not hide. DEBUG
        is fixed because the type of that exception depends on it."""
        monkeypatch.setitem(app.config, 'DEBUG', False)
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        document = _owned_feed(fields={'following': 12345})
        with pytest.raises(httpx.HTTPError):
            actor_json_to_model(document, '~news', PEER)
        assert db.session.query(Feed).count() == 0


class TestInboxResolution:
    """The inbox stored for a feed: the shared inbox, then the actor's own, then an empty string."""

    def test_shared_inbox_wins_when_endpoints_is_present(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'endpoints': {'sharedInbox': f'https://{PEER}/inbox'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.ap_inbox_url == f'https://{PEER}/inbox'

    def test_the_actors_own_inbox_is_used_without_endpoints(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.ap_inbox_url == f'{_feed_id()}/inbox'

    def test_neither_endpoints_nor_inbox_stores_an_empty_inbox(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(omit=('inbox',))
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert feed.ap_inbox_url == ''


class TestApIdFromAddress:
    """Callers pass the address with and without the `~` that marks a feed."""

    def test_sigil_prefixed_address_loses_the_sigil(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.ap_id == f'news@{PEER}'

    def test_bare_address_keeps_all_of_its_characters(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), 'news', PEER)
        assert feed.ap_id == f'news@{PEER}'

    def test_both_arms_lower_case_the_address_and_the_server(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~NeWs', PEER)
        assert feed.ap_id == f'news@{PEER}'
        assert feed.ap_domain == PEER


class TestScalarOptionalFields:
    """Each optional field, present and absent. Coverage does not record the two sides of a conditional expression, so
    it would not show a missing one."""

    def test_every_scalar_optional_present_is_copied(
            self, app, db_session, site, http_mock):
        _peer_with_one_owner(http_mock)
        site.enable_nsfw = True
        db.session.commit()
        document = _owned_feed(fields={
            'sensitive': True,
            'summary': '<p>the summary</p>',
            'source': {'content': 'the *source*'},
            'published': '2024-01-02T03:04:05Z',
            'updated': '2024-03-04T05:06:07Z',
            'followers': f'{_feed_id()}/followers',
        })

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed.nsfw is True
        assert feed.created_at == datetime(2024, 1, 2, 3, 4, 5)
        assert feed.last_edit == datetime(2024, 3, 4, 5, 6, 7)
        assert feed.ap_followers_url == f'{_feed_id()}/followers'
        assert feed.ap_following_url == _following_url()

    def test_every_scalar_optional_absent_takes_its_default(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        before = utcnow()

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed.nsfw is False
        assert before <= feed.created_at <= utcnow()
        assert before <= feed.last_edit <= utcnow()
        assert feed.ap_followers_url is None
        assert feed.description == ''


class TestWhitespaceInThePeersNames:
    """A peer's names are stripped before they are stored."""

    def test_a_padded_preferred_username_is_stripped_into_the_name_column(
            self, app, db_session, http_mock):
        """`/f/<name>` finds a feed by machine_name, so padding there would make the feed unreachable at its own
        address."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'preferredUsername': ' news '})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.name == 'news'
        assert db.session.query(Feed).one().name == 'news'
        assert feed.machine_name == 'news', \
            'both columns come from one validated name (D1372)'

    def test_a_padded_name_is_stripped_into_the_title_column(
            self, app, db_session, http_mock):
        """Tabs and newlines, not only spaces."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'name': '\t The News \n'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.title == 'The News'
        assert db.session.query(Feed).one().title == 'The News'


class TestDescription:
    """The description: from `summary`, otherwise `content`, cleaned as HTML and wrapped in a paragraph when it is bare
    text. A Markdown `source` takes precedence over the HTML."""

    def test_summary_becomes_the_description(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': '<p>a summary</p>'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>a summary</p>'
        assert 'a summary' in feed.description

    def test_content_is_used_when_there_is_no_summary(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'content': '<p>some content</p>'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>some content</p>'

    def test_summary_wins_when_both_are_present(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': '<p>a summary</p>',
                                       'content': '<p>some content</p>'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>a summary</p>'

    def test_neither_leaves_the_description_empty(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.description_html == ''
        assert feed.description == ''

    def test_an_empty_summary_leaves_the_description_empty(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': ''})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == ''

    def test_a_null_summary_leaves_the_description_empty(self, app, db_session, http_mock):
        """A null summary and an absent one must store the same thing."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': None})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed.description_html == ''

    def test_bare_text_summary_is_wrapped_in_a_paragraph(
            self, app, db_session, http_mock):
        """PeerTube publishes bare text."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': 'plain text'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>plain text</p>'

    def test_html_summary_is_not_wrapped(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': '<p>already wrapped</p>'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>already wrapped</p>'

    def test_markdown_source_overrides_the_html(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={
            'summary': '<p>the html</p>',
            'source': {'content': 'the **markdown**', 'mediaType': 'text/markdown'},
        })
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description == 'the **markdown**'
        assert '<strong>markdown</strong>' in feed.description_html

    def test_a_source_that_is_not_markdown_leaves_the_html_alone(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={
            'summary': '<p>the html</p>',
            'source': {'content': 'the **markdown**', 'mediaType': 'text/html'},
        })
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == '<p>the html</p>'
        assert 'the html' in feed.description
        assert '**markdown**' not in feed.description

    def test_source_without_summary_or_content_reaches_the_constructors_description(
            self, app, db_session, http_mock):
        """With a summary or content, the description is worked out again after the row is built. Only here does the
        value given to the constructor survive."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'source': {'content': 'the *source* only'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.description_html == ''
        assert feed.description == 'the *source* only'


class TestIcon:
    """The feed's icon, by the shape of `icon`. Of a list the last entry is taken."""

    def test_icon_as_a_dict(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/a.png').respond(404)
        document = _owned_feed(fields={'icon': {'url': f'https://{PEER}/a.png'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert db.session.get(File, feed.icon_id).source_url == f'https://{PEER}/a.png'

    def test_icon_as_a_list_takes_the_last_entry(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/large.png').respond(404)
        document = _owned_feed(fields={'icon': [
            {'url': f'https://{PEER}/small.png'},
            {'url': f'https://{PEER}/large.png'},
        ]})
        feed = actor_json_to_model(document, '~news', PEER)
        assert db.session.get(File, feed.icon_id).source_url == f'https://{PEER}/large.png'

    def test_icon_as_a_bare_string(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/a.png').respond(404)
        document = _owned_feed(fields={'icon': f'https://{PEER}/a.png'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert db.session.get(File, feed.icon_id).source_url == f'https://{PEER}/a.png'

    def test_icon_of_an_unrecognised_shape_creates_no_file(
            self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'icon': {'mediaType': 'image/png'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.icon_id is None
        assert db.session.query(File).count() == 0

    def test_null_icon_creates_no_file(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'icon': None})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.icon_id is None

    def test_absent_icon_creates_no_file(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.icon_id is None
        assert db.session.query(File).count() == 0


class TestImage:
    """The feed's banner, by the shape of `image`. Of a list the first entry is taken."""

    def test_image_as_a_dict(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/c.png').respond(404)
        document = _owned_feed(fields={'image': {'url': f'https://{PEER}/c.png'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert db.session.get(File, feed.image_id).source_url == f'https://{PEER}/c.png'

    def test_image_as_a_list_takes_the_first_entry(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/first.png').respond(404)
        document = _owned_feed(fields={'image': [
            {'url': f'https://{PEER}/first.png'},
            {'url': f'https://{PEER}/second.png'},
        ]})
        feed = actor_json_to_model(document, '~news', PEER)
        assert db.session.get(File, feed.image_id).source_url == f'https://{PEER}/first.png'

    def test_image_as_a_bare_string_is_taken(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'image': f'https://{PEER}/c.png'})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.image.source_url == f'https://{PEER}/c.png'

    def test_null_image_creates_no_file(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'image': None})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.image_id is None

    def test_absent_image_creates_no_file(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed.image_id is None


class TestRemoteImageResizing:
    """A new feed's icon and banner are always sent for resizing, whatever `cache_remote_images_locally` says.

    The task runs inline here, and its fetch of the image is the evidence: http_mock fails the test if the registered
    url is never requested. A 404 is served so that nothing is resized or written."""

    def test_icon_is_sent_for_resizing(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/a.png').respond(404)
        document = _owned_feed(fields={'icon': {'url': f'https://{PEER}/a.png'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.icon_id is not None

    def test_banner_is_sent_for_resizing(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        http_mock.get(f'https://{PEER}/c.png').respond(404)
        document = _owned_feed(fields={'image': {'url': f'https://{PEER}/c.png'}})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed.image_id is not None


class TestChildFeeds:
    """`childFeeds` links each listed feed to this one, through the child's parent_feed_id. Anything but a list is
    ignored and logged, and the feed itself is still stored.

    The worker runs inline here and ends by removing the session, so the tests query again instead of reading the
    returned object."""

    def test_a_child_feed_is_linked_to_its_parent(self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        child_id = _child_feed(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock)
        document = _owned_feed(fields={'childFeeds': [f'https://{PEER}/f/childfeed']})

        actor_json_to_model(document, '~news', PEER)

        parent = db.session.query(Feed).filter_by(ap_profile_id=_feed_id()).one()
        assert db.session.get(Feed, child_id).parent_feed_id == parent.id

    def test_an_empty_child_feed_list_links_nothing(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'childFeeds': []})
        feed = actor_json_to_model(document, '~news', PEER)
        assert feed is not None
        assert db.session.query(Feed).filter(Feed.parent_feed_id.isnot(None)).count() == 0

    def test_no_child_feeds_key_links_nothing(self, app, db_session, http_mock):
        _peer_with_one_owner(http_mock)
        feed = actor_json_to_model(_owned_feed(), '~news', PEER)
        assert feed is not None
        assert db.session.query(Feed).filter(Feed.parent_feed_id.isnot(None)).count() == 0

    def test_null_child_feeds_leaves_the_feed_fully_ingested(self, app, db_session, http_mock, caplog):
        """By now the feed, its members and its items are committed, so raising would hide from the caller that they
        exist. The warning names the feed and the type of the value, which is all an operator has to go on."""
        instance = peer_instance(PEER)
        owner = _owner(instance)
        community = _remote_community(instance, 'memes')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock, [community.ap_profile_id])
        document = _owned_feed(fields={'childFeeds': None})

        with caplog.at_level('WARNING'):
            feed = actor_json_to_model(document, '~news', PEER)

        assert feed is not None
        assert db.session.query(Feed).filter_by(ap_profile_id=_feed_id()).count() == 1
        assert db.session.query(FeedMember).count() == 1
        assert db.session.query(FeedItem).count() == 1
        assert db.session.query(Feed).filter(Feed.parent_feed_id.isnot(None)).count() == 0

        ignored = [r for r in caplog.records if "'childFeeds'" in r.getMessage()]
        assert len(ignored) == 1
        assert ignored[0].levelname == 'WARNING'
        assert _feed_id() in ignored[0].getMessage()
        assert 'it is a NoneType, not a list' in ignored[0].getMessage()
        assert 'no child feed is linked' in ignored[0].getMessage()

    def test_a_string_of_child_feeds_links_nothing(self, app, db_session, http_mock):
        """A string can be iterated, and each character looked up as a feed's address: a peer could then reparent
        somebody else's feed. The decoy is a feed that such a lookup would find."""
        instance = peer_instance(PEER)
        owner = _owner(instance)
        decoy_id = _single_character_feed(instance, 'a')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock)
        document = _owned_feed(fields={'childFeeds': 'a'})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed is not None
        assert db.session.query(Feed).filter_by(ap_profile_id=_feed_id()).count() == 1
        assert db.session.get(Feed, decoy_id).parent_feed_id is None

    def test_a_mapping_of_child_feeds_links_nothing(self, app, db_session, http_mock):
        """A mapping iterates its keys, so this would link the child as a list does, silently dropping the values."""
        instance = peer_instance(PEER)
        owner = _owner(instance)
        child_id = _child_feed(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock)
        document = _owned_feed(
            fields={'childFeeds': {f'https://{PEER}/f/childfeed': 'whatever'}})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed is not None
        assert db.session.query(Feed).filter_by(ap_profile_id=_feed_id()).count() == 1
        assert db.session.get(Feed, child_id).parent_feed_id is None


class TestFeedRefetchAfterCommit:
    """The object returned is the committed row, with the count that the FeedItem loop added to it."""

    def test_the_returned_feed_is_the_committed_row(self, app, db_session, http_mock):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        community = _remote_community(instance, 'memes')
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock, [community.ap_profile_id])

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        stored = db.session.query(Feed).filter_by(ap_profile_id=_feed_id()).one()
        assert feed.id == stored.id
        assert stored.num_communities == 1


class TestConcurrentInsert:
    """Another worker may store the same feed after this call looked for it and before it commits. The row that won is
    returned.

    find_instance_id runs in between, so the test replaces it with one that first commits the rival row. The collision
    is then a real unique violation in Postgres."""

    def test_a_rival_commit_during_the_call_returns_the_row_that_won(
            self, app, db_session, http_mock, monkeypatch):
        instance = peer_instance(PEER)
        owner = _owner(instance)
        _register_owners(http_mock, [owner.ap_profile_id])
        _register_following(http_mock)
        document = _owned_feed()
        real_find_instance_id = activitypub_util.find_instance_id

        def commit_the_rival_row_first(server, **kwargs):
            instance_id = real_find_instance_id(server, **kwargs)
            rival = Feed(name='rivalnews', title='the row that won',
                         instance_id=instance.id, ap_domain=PEER,
                         ap_profile_id=document['id'].lower(),
                         ap_public_url=document['id'])
            db.session.add(rival)
            db.session.commit()
            return instance_id

        monkeypatch.setattr(activitypub_util, 'find_instance_id',
                            commit_the_rival_row_first)

        result = actor_json_to_model(document, '~news', PEER)

        assert result is not None
        assert result.title == 'the row that won'
        assert result.ap_profile_id == document['id'].lower()
        assert db.session.query(Feed).count() == 1
        assert db.session.query(FeedMember).count() == 0


class TestWhenThePeerSaysTheFeedWasCreated:
    """`published` and `updated` go into DateTime columns, where text Postgres cannot read would fail the commit and
    lose the feed. An unreadable one falls back to now, each separately."""

    @pytest.mark.parametrize('published, updated', [
        ('whenever', '2024-01-01T00:00:00Z'),
        ('2024-01-01T00:00:00Z', 'whenever'),
        ('whenever', 'whenever'),
        ('', ''),
        (5, []),
        ('2024-13-45T99:99:99Z', '2024-13-45T99:99:99Z'),
    ])
    def test_the_feed_is_created_whichever_timestamp_is_unreadable(
            self, app, db_session, http_mock, published, updated):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'published': published, 'updated': updated})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed is not None
        assert feed.created_at is not None
        assert feed.last_edit is not None

    def test_readable_timestamps_are_converted_to_utc(self, app, db_session,
                                                      http_mock):
        """Stored as text, Postgres would drop the offset and the time would be hours wrong."""
        from datetime import datetime

        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'published': '2024-01-01T00:00:00+05:00',
                                       'updated': '2024-06-01T12:00:00+02:00'})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed.created_at == datetime(2023, 12, 31, 19, 0)
        assert feed.last_edit == datetime(2024, 6, 1, 10, 0)

    def test_a_document_with_neither_timestamp_gets_now(self, app, db_session,
                                                        http_mock):
        from app.models import utcnow

        _peer_with_one_owner(http_mock)
        before = utcnow()

        feed = actor_json_to_model(_owned_feed(), '~news', PEER)

        assert feed.created_at >= before
        assert feed.last_edit >= before


class TestTheActorNameD1372:
    """Names and summaries of the wrong type or length. The helper and the other branches are tested in
    tests/test_ap_actor_names.py."""

    @pytest.mark.parametrize('value', [None, 5, [], {}, True, ['news'], '', '   '])
    def test_an_unusable_preferred_username_is_refused_cleanly(
            self, app, db_session, http_mock, value):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'preferredUsername': value})

        assert actor_json_to_model(document, '~news', PEER) is None
        assert db.session.query(Feed).count() == 0

    def test_a_name_wider_than_the_columns_is_cut(self, app, db_session, http_mock):
        """One value fills both Feed.name and Feed.machine_name, and the narrower, machine_name, holds 50 characters."""
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'preferredUsername': 'n' * 300})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed.name == 'n' * 50
        assert feed.machine_name == 'n' * 50
        db.session.commit()  # a name too long would raise DataError here

    @pytest.mark.parametrize('value', [5, [], {}, True, ['News'], '   '])
    def test_an_unusable_title_falls_back_to_the_actor_name(
            self, app, db_session, http_mock, value):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'name': value})

        assert actor_json_to_model(document, '~news', PEER).title == 'news'

    @pytest.mark.parametrize('value', [5, [], {}, True, {'value': 'hi'}])
    def test_an_unusable_summary_never_reaches_the_column(
            self, app, db_session, http_mock, value):
        _peer_with_one_owner(http_mock)
        document = _owned_feed(fields={'summary': value})

        feed = actor_json_to_model(document, '~news', PEER)

        assert feed.description_html == ''
        db.session.commit()  # a value psycopg cannot adapt would raise here
