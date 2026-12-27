"""`resolve_remote_post_from_search` (app/activitypub/util.py): from a url to a stored Post. Its callers include the
search page and an inbox `Move`, so a peer can choose the url.

It fetches the url, unwraps NodeBB's two containers (a Conversation, and an OrderedCollection whose first entry is the
post), checks that the author is on the document's host, and creates the post or reply.

The author walk and the host check are a second copy of `create_resolved_object`'s, so they have tests of their own
here. Each test registers exactly the routes it expects to be fetched: `http_mock` fails one left unused, and any
request without a route.
"""

from datetime import datetime

import pytest

from app import db
from app.activitypub.util import (create_resolved_object,
                                  resolve_remote_post_from_search)
from app.models import ActivityPubLog, CommunityBan, Post, PostReply
from tests.factories import (AS_PUBLIC_URI, PEER_OBJECT_HOST, PEER_OBJECT_URI, make_community,
                             make_post, make_site, note_document, resolvable_remote_author,
                             seed_community_owner, serve_remote_object)

URI = PEER_OBJECT_URI
AUTHOR_URI = f'https://{PEER_OBJECT_HOST}/users/alice'
TOPIC_URI = f'https://{PEER_OBJECT_HOST}/topic/1'
# The id the wrapper documents declare. It differs from URI because a row stored under URI is returned before anything
# is fetched, and the test would prove nothing.
DOC_URI = f'https://{PEER_OBJECT_HOST}/objects/declared'
ITEM_URI = f'https://{PEER_OBJECT_HOST}/objects/item'
OTHER_HOST = 'other.example'
PARENT_URI = f'https://{PEER_OBJECT_HOST}/objects/parent'
REPLY_URI = f'https://{PEER_OBJECT_HOST}/objects/reply2'

pytestmark = pytest.mark.usefixtures('no_real_sleeping')


@pytest.fixture
def peer_author(db_session):
    """The instance and remote user the documents are attributed to, stored so that finding the author makes no
    request.
    """
    make_site()
    instance = seed_community_owner(PEER_OBJECT_HOST)
    return resolvable_remote_author(instance, 'alice')


def public_note(uri=URI, attributed_to=AUTHOR_URI):
    """A public Note, because create_post refuses one that is not, by an author on its own host."""
    return note_document(attributed_to=attributed_to, uri=uri,
                         fields={'to': [AS_PUBLIC_URI]})


def conversation(posts=TOPIC_URI):
    return {'id': DOC_URI, 'type': 'Conversation', 'posts': posts}


def ordered_collection(items=None, total=1, **overrides):
    """NodeBB's topic: a collection whose first entry is the post."""
    document = {'id': DOC_URI, 'type': 'OrderedCollection', 'totalItems': total,
                'orderedItems': [ITEM_URI] if items is None else items}
    document.update(overrides)
    return document


class TestTheEntryShortCircuit:
    """No route is registered, so a fetch would fail the test."""

    def test_a_uri_already_in_the_database_returns_without_fetching(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        existing = make_post(community, peer_author, ap_id=URI)

        assert resolve_remote_post_from_search(URI).id == existing.id


class TestTheFetchFailing:
    """No usable document at the url."""

    def test_a_404_returns_none(self, app, peer_author, http_mock):
        serve_remote_object(http_mock, URI, {'error': 'gone'}, status=404)

        assert resolve_remote_post_from_search(URI) is None

    def test_an_empty_json_document_returns_none(self, app, peer_author, http_mock):
        serve_remote_object(http_mock, URI, {})

        assert resolve_remote_post_from_search(URI) is None


class TestTheSecondExistenceCheck:
    """The document's own `id` is looked up as well, because one object may be reachable at several urls."""

    def test_a_document_whose_id_is_already_stored_returns_that_row(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=ITEM_URI)
        serve_remote_object(http_mock, URI, public_note(uri=ITEM_URI))

        assert resolve_remote_post_from_search(URI).id == stored.id

    @pytest.mark.parametrize('id_value', ['absent', None])
    def test_a_document_with_no_id_is_refused(self, app, peer_author, http_mock, id_value):
        """The peer chooses the document. A null `id` counts as a missing one."""
        document = public_note()
        if id_value == 'absent':
            del document['id']
        else:
            document['id'] = id_value
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.count() == 0


class TestTheConversationRefetch:
    """A Conversation whose `posts` is a url is replaced by the document at that url. Each test but the first and last
    breaks one of the four conditions for that.
    """

    def test_all_four_conjuncts_true_refetches_and_uses_the_second_document(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=ITEM_URI)
        serve_remote_object(http_mock, URI, conversation())
        serve_remote_object(http_mock, TOPIC_URI, public_note(uri=ITEM_URI))

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_no_type_key_does_not_refetch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        document = conversation()
        del document['type']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_a_different_type_does_not_refetch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        serve_remote_object(http_mock, URI, conversation() | {'type': 'Note'})

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_no_posts_key_does_not_refetch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        document = conversation()
        del document['posts']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_a_posts_value_that_is_not_a_string_does_not_refetch(self, app, peer_author, http_mock):
        """`posts` as an embedded list, not a url."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        serve_remote_object(http_mock, URI, conversation(posts=[TOPIC_URI]))

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_a_refetch_that_fails_returns_none(self, app, peer_author, http_mock):
        serve_remote_object(http_mock, URI, conversation())
        serve_remote_object(http_mock, TOPIC_URI, {'error': 'gone'}, status=404)

        assert resolve_remote_post_from_search(URI) is None


class TestTheOrderedCollectionBranch:
    """An OrderedCollection with entries is replaced by the document its first entry names. Each
    `does_not_take_the_branch` test breaks one of the conditions for that.
    """

    def test_all_six_conjuncts_true_resolves_the_first_item(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=ITEM_URI)
        serve_remote_object(http_mock, URI, ordered_collection())
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_no_type_key_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        document = ordered_collection()
        del document['type']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_a_different_type_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        serve_remote_object(http_mock, URI, ordered_collection() | {'type': 'Collection'})

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_no_total_items_key_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        document = ordered_collection()
        del document['totalItems']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_zero_total_items_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        serve_remote_object(http_mock, URI, ordered_collection(total=0))

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_no_ordered_items_key_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        document = ordered_collection()
        del document['orderedItems']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_ordered_items_that_is_not_a_list_does_not_take_the_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=DOC_URI)
        serve_remote_object(http_mock, URI, ordered_collection(items=ITEM_URI))

        assert resolve_remote_post_from_search(URI).id == stored.id

    def test_an_item_fetch_that_fails_returns_none(self, app, peer_author, http_mock):
        serve_remote_object(http_mock, URI, ordered_collection())
        serve_remote_object(http_mock, ITEM_URI, {'error': 'gone'}, status=404)

        assert resolve_remote_post_from_search(URI) is None


class TestBothWrappersTogether:
    """Three fetches: the Conversation, the topic, and the topic's first entry."""

    def test_a_conversation_wrapping_a_collection_resolves_the_first_item(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        stored = make_post(community, peer_author, ap_id=ITEM_URI)
        serve_remote_object(http_mock, URI, conversation())
        serve_remote_object(http_mock, TOPIC_URI, ordered_collection())
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        assert resolve_remote_post_from_search(URI).id == stored.id


class TestTheUriAndUriDomainReassignment:
    """A collection may name a post on another host. The author is then compared with that host, not with the one the
    caller asked about.
    """

    def test_a_collection_may_redirect_the_resolution_to_another_host(self, app, peer_author, http_mock):
        """The post is not stored beforehand: a stored one would be returned before the hosts are compared."""
        other_uri = f'https://{OTHER_HOST}/objects/elsewhere'
        other_author = f'https://{OTHER_HOST}/users/mallory'
        other_instance = seed_community_owner(OTHER_HOST)
        resolvable_remote_author(other_instance, 'mallory')
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = public_note(uri=other_uri, attributed_to=other_author)
        document['audience'] = community.ap_profile_id
        serve_remote_object(http_mock, URI, ordered_collection(items=[other_uri]))
        serve_remote_object(http_mock, other_uri, document)

        result = resolve_remote_post_from_search(URI)

        assert result.ap_id == other_uri
        assert result.author.ap_profile_id == other_author
        assert Post.query.filter_by(ap_id=other_uri).count() == 1


def resolvable(document, community, **extra):
    """A document that can reach creation: it names a stored community in `audience`."""
    document = dict(document)
    document['audience'] = community.ap_profile_id
    document.update(extra)
    return document


class TestThisCopysAttributedToWalk:
    """The same shapes of `attributedTo` that are tested for `create_resolved_object`, whose walk is separate code. Of
    a list, only the first entry that is a url or a Person object counts.
    """

    def test_a_string_author_on_the_uris_host_is_used(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        assert resolve_remote_post_from_search(URI).author.id == peer_author.id

    def test_a_person_dict_in_a_list_is_used(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = resolvable(public_note(attributed_to=[{'type': 'Person', 'id': AUTHOR_URI}]), community)
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI).author.id == peer_author.id

    def test_a_bare_string_in_a_list_is_used(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=[AUTHOR_URI]), community))

        assert resolve_remote_post_from_search(URI).author.id == peer_author.id

    def test_a_non_person_dict_does_not_end_the_search(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Service', 'id': f'https://{OTHER_HOST}/users/svc'}, AUTHOR_URI]
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=attributed_to), community))

        assert resolve_remote_post_from_search(URI).author.id == peer_author.id

    def test_a_person_dict_ends_the_search_even_when_it_yields_nothing(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Person', 'id': {'nested': 'not a string'}}, AUTHOR_URI]
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=attributed_to), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_person_dict_on_another_host_ends_the_search_too(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Person', 'id': f'https://{OTHER_HOST}/users/mallory'}, AUTHOR_URI]
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=attributed_to), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_bare_embedded_object_is_used(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = {'type': 'Person', 'id': AUTHOR_URI}
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=attributed_to), community))

        assert resolve_remote_post_from_search(URI).author.id == peer_author.id

    def test_a_list_of_neither_shape_runs_off_the_end_and_refuses(self, app, peer_author, http_mock):
        """The walk ends without having found an author."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Service', 'id': f'https://{OTHER_HOST}/users/svc'}, 42, None]
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=attributed_to), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_no_attributed_to_key_refuses(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = resolvable(public_note(), community)
        del document['attributedTo']
        serve_remote_object(http_mock, URI, document)

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


def author_lookup_spy(monkeypatch, user):
    """Stand in for find_actor_or_create, returning `user`. A recorded url shows that the host check let the author
    through.
    """
    asked = []

    def lookup(actor, *args, **kwargs):
        asked.append(actor)
        return user

    monkeypatch.setattr('app.activitypub.util.find_actor_or_create', lookup)
    return asked


class TestThisCopysDomainGate:
    """The author must be on the document's host. Hosts are compared, so a capital or an explicit port makes no
    difference, and a url that urlparse refuses has no host and is refused. The port test stubs the author lookup,
    which matches the exact url.
    """

    def test_an_author_on_another_host_is_refused(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        other_author = f'https://{OTHER_HOST}/users/mallory'
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=other_author), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_case_difference_in_the_author_host_is_created(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        mixed = f'https://{PEER_OBJECT_HOST.capitalize()}/users/alice'
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=mixed), community))

        assert resolve_remote_post_from_search(URI).ap_id == URI

    def test_an_explicit_default_port_on_the_author_is_created(self, app, peer_author, http_mock, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        ported = f'https://{PEER_OBJECT_HOST}:443/users/alice'
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=ported), community))
        passed_the_gate = author_lookup_spy(monkeypatch, peer_author)

        assert resolve_remote_post_from_search(URI).ap_id == URI
        assert passed_the_gate == [ported]

    def test_an_author_uri_urlparse_rejects_is_refused_without_raising(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        broken = 'https://[broken/users/alice'
        serve_remote_object(http_mock, URI, resolvable(public_note(attributed_to=broken), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestTheFindCommunityFallback:
    """A topic's `audience` names the community when its first post does not."""

    def test_the_topics_audience_is_used_when_the_item_has_none(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection() | {'audience': community.ap_profile_id}
        serve_remote_object(http_mock, URI, collection)
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        result = resolve_remote_post_from_search(URI)

        assert result.ap_id == ITEM_URI
        assert result.community_id == community.id

    def test_no_audience_anywhere_returns_none(self, app, peer_author, http_mock):
        make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, ordered_collection())
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=ITEM_URI).count() == 0


class TestThisCopysInReplyToSplit:
    """`inReplyTo` counts as present unless it is null. `create_resolved_object` tests whether it is empty instead, so
    the two differ for an empty string.
    """

    def test_an_empty_string_in_reply_to_takes_the_reply_branch(self, app, peer_author, http_mock):
        """It is treated as a reply to nothing, so nothing is created. `create_resolved_object` makes a post of the
        same document.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community, inReplyTo=''))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_null_in_reply_to_takes_the_post_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community, inReplyTo=None))

        assert resolve_remote_post_from_search(URI).ap_id == URI

    def test_no_in_reply_to_key_takes_the_post_branch(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        assert resolve_remote_post_from_search(URI).ap_id == URI


class TestTheReplyPathWorksHereToo:
    """A reply found by its url is created under its parent."""

    def test_a_well_formed_public_reply_is_created(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = make_post(community, peer_author, ap_id=PARENT_URI)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community, inReplyTo=PARENT_URI))

        result = resolve_remote_post_from_search(URI)

        assert PostReply.query.filter_by(ap_id=URI).count() == 1
        assert result.id == post.id


class TestTheInboundCreateGate:
    """The author of a fetched document must pass the checks an inbound Create does, `can_create_post` or
    `can_create_post_reply`. The callers check at most the person who asked.
    """

    def test_a_post_by_an_author_banned_from_the_community_is_not_stored(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        db.session.add(CommunityBan(community_id=community.id, user_id=peer_author.id))
        db.session.commit()
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_reply_by_an_author_banned_from_the_community_is_not_stored(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        make_post(community, peer_author, ap_id=PARENT_URI)
        db.session.add(CommunityBan(community_id=community.id, user_id=peer_author.id))
        db.session.commit()
        serve_remote_object(http_mock, URI, resolvable(public_note(), community, inReplyTo=PARENT_URI))

        assert resolve_remote_post_from_search(URI) is None
        assert PostReply.query.filter_by(ap_id=URI).count() == 0

    def test_a_post_attributed_to_a_community_is_not_stored(self, app, peer_author, http_mock, monkeypatch):
        """A peer can attribute a document to a Group, and the checks read fields that only a User has."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))
        author_lookup_spy(monkeypatch, community)

        assert resolve_remote_post_from_search(URI) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestTheEnrichment:
    """`published` sets a post's `posted_at` and `last_active`. For a reply it sets the reply's `posted_at` and the
    parent post's `last_active`.
    """

    def test_published_lands_on_posted_at_and_last_active(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = resolvable(public_note(), community, published='2024-01-01T00:00:00Z')
        serve_remote_object(http_mock, URI, document)

        result = resolve_remote_post_from_search(URI)

        assert result.posted_at == datetime(2024, 1, 1, 0, 0)
        assert result.last_active == datetime(2024, 1, 1, 0, 0)

    def test_without_published_the_row_keeps_its_creation_time(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        result = resolve_remote_post_from_search(URI)

        assert result.posted_at is not None
        assert result.posted_at != datetime(2024, 1, 1, 0, 0)

    def test_a_replys_published_reaches_posted_at_and_its_parents_last_active(
            self, app, peer_author, http_mock):
        """Creating the reply sets the parent's `last_active` to now. Without the correction, looking up an old reply
        would move its thread to the top of the community.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = make_post(community, peer_author, ap_id=PARENT_URI)
        document = resolvable(public_note(), community, inReplyTo=PARENT_URI,
                              published='2024-01-01T00:00:00Z')
        serve_remote_object(http_mock, URI, document)

        resolve_remote_post_from_search(URI)

        reply = PostReply.query.filter_by(ap_id=URI).one()
        assert reply.posted_at == datetime(2024, 1, 1, 0, 0)
        assert post.last_active == datetime(2024, 1, 1, 0, 0)
        assert reply.post_id == post.id

    def test_the_two_resolvers_now_agree_about_a_replys_parent(
            self, app, peer_author, http_mock):
        """A document must leave the same order behind whether it arrives by search or by the inbox, which uses
        `create_resolved_object`.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        searched = make_post(community, peer_author, ap_id=PARENT_URI)
        document = resolvable(public_note(), community, inReplyTo=PARENT_URI,
                              published='2024-01-01T00:00:00Z')
        serve_remote_object(http_mock, URI, document)

        resolve_remote_post_from_search(URI)

        inbox_parent = make_post(community, peer_author,
                                 ap_id=PARENT_URI + '/other')
        other = dict(document, id=URI + '/other', inReplyTo=inbox_parent.ap_id)
        create_resolved_object(other['id'], other, PEER_OBJECT_HOST, community,
                               None, False)

        assert inbox_parent.last_active == searched.last_active


class TestTheReturnShape:
    """A reply resolves to its parent post, not to itself."""

    def test_a_post_resolves_to_itself(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        result = resolve_remote_post_from_search(URI)

        assert isinstance(result, Post)
        assert result.ap_id == URI

    def test_a_reply_resolves_to_its_parent_post(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = make_post(community, peer_author, ap_id=PARENT_URI)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community, inReplyTo=PARENT_URI))

        result = resolve_remote_post_from_search(URI)

        assert isinstance(result, Post)
        assert result.id == post.id
        assert PostReply.query.filter_by(ap_id=URI).one().post_id == post.id


class Recorder:
    """Stands in for get_nodebb_replies_in_background and records whether it was called directly or through `.delay`.
    Celery is eager in the tests, so the two have the same effect and only a recording can tell them apart.
    """

    def __init__(self):
        self.inline = []
        self.delayed = []

    def __call__(self, *args):
        self.inline.append(args)

    def delay(self, *args):
        self.delayed.append(args)


class TestTheNodebbBackgroundDispatch:
    """The topic's other entries are its replies, and a background task fetches them."""

    def test_debug_true_calls_the_task_inline(self, app, peer_author, http_mock, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr('app.activitypub.util.get_nodebb_replies_in_background', recorder)
        monkeypatch.setitem(app.config, 'DEBUG', True)
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[ITEM_URI, REPLY_URI], total=2)
        collection['audience'] = community.ap_profile_id
        serve_remote_object(http_mock, URI, collection)
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        resolve_remote_post_from_search(URI)

        assert recorder.inline == [([REPLY_URI], community.id)]
        assert recorder.delayed == []

    def test_debug_false_calls_the_task_through_delay(self, app, peer_author, http_mock, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr('app.activitypub.util.get_nodebb_replies_in_background', recorder)
        monkeypatch.setitem(app.config, 'DEBUG', False)
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[ITEM_URI, REPLY_URI], total=2)
        collection['audience'] = community.ap_profile_id
        serve_remote_object(http_mock, URI, collection)
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        resolve_remote_post_from_search(URI)

        assert recorder.delayed == [([REPLY_URI], community.id)]
        assert recorder.inline == []

    def test_a_single_item_topic_dispatches_nothing(self, app, peer_author, http_mock, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr('app.activitypub.util.get_nodebb_replies_in_background', recorder)
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(total=1)
        collection['audience'] = community.ap_profile_id
        serve_remote_object(http_mock, URI, collection)
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        resolve_remote_post_from_search(URI)

        assert recorder.inline == [] and recorder.delayed == []

    def test_a_document_that_is_not_a_topic_dispatches_nothing(self, app, peer_author, http_mock, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr('app.activitypub.util.get_nodebb_replies_in_background', recorder)
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, resolvable(public_note(), community))

        resolve_remote_post_from_search(URI)

        assert recorder.inline == [] and recorder.delayed == []


class TestTheTopicsTotalItemsIsAPeersClaim:
    """`totalItems` and `orderedItems` are the peer's claims. A collection whose values cannot be used is not treated
    as a topic.
    """

    def resolve(self, http_mock, monkeypatch, community, collection):
        """Serve `collection` at URI, addressed to `community`, and return the Recorder in place of the task."""
        recorder = Recorder()
        monkeypatch.setattr('app.activitypub.util.get_nodebb_replies_in_background',
                            recorder)
        collection['audience'] = community.ap_profile_id
        serve_remote_object(http_mock, URI, collection)
        return recorder

    @pytest.mark.parametrize('total', ['2', 2.5, [], {}, None])
    def test_a_total_that_is_not_a_number_is_not_a_topic(
            self, app, peer_author, http_mock, monkeypatch, total):
        """The collection then resolves to nothing, because it has no `attributedTo` of its own."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[ITEM_URI, REPLY_URI], total=2)
        collection['totalItems'] = total

        recorder = self.resolve(http_mock, monkeypatch, community, collection)

        assert resolve_remote_post_from_search(URI) is None
        assert recorder.inline == [] and recorder.delayed == []

    def test_a_total_of_true_is_an_int_and_dispatches_nothing(
            self, app, peer_author, http_mock, monkeypatch):
        """True is an int in Python, so it passes the type check. It is not greater than 1, so no replies are fetched,
        but the post must still arrive.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[ITEM_URI, REPLY_URI], total=2)
        collection['totalItems'] = True
        recorder = self.resolve(http_mock, monkeypatch, community, collection)
        serve_remote_object(http_mock, ITEM_URI, public_note(uri=ITEM_URI))

        result = resolve_remote_post_from_search(URI)

        assert isinstance(result, Post)
        assert result.ap_id == ITEM_URI
        assert recorder.inline == [] and recorder.delayed == []

    def test_items_that_are_not_a_list_are_not_a_topic(
            self, app, peer_author, http_mock, monkeypatch):
        """The first item of a string is a character, which must not be fetched."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(total=2)
        collection['orderedItems'] = 'not a list'

        recorder = self.resolve(http_mock, monkeypatch, community, collection)

        assert resolve_remote_post_from_search(URI) is None
        assert recorder.inline == [] and recorder.delayed == []

    def test_an_empty_list_of_items_is_not_a_topic(
            self, app, peer_author, http_mock, monkeypatch):
        """A peer can claim two items and send none."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[], total=2)

        recorder = self.resolve(http_mock, monkeypatch, community, collection)

        assert resolve_remote_post_from_search(URI) is None
        assert recorder.inline == [] and recorder.delayed == []

    def test_the_dispatch_reads_the_topic_and_not_the_post_it_resolved(
            self, app, peer_author, http_mock, monkeypatch):
        """The first post has a `totalItems` and `orderedItems` of its own here, which must not be used."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        collection = ordered_collection(items=[ITEM_URI, REPLY_URI], total=2)
        recorder = self.resolve(http_mock, monkeypatch, community, collection)
        note = public_note(uri=ITEM_URI)
        note['totalItems'] = 9
        note['orderedItems'] = ['https://remote.example/objects/decoy']
        serve_remote_object(http_mock, ITEM_URI, note)

        resolve_remote_post_from_search(URI)

        assert recorder.delayed == [([REPLY_URI], community.id)]


class TestThePublishedTimeThisResolverWrites:
    """`published` goes into two timestamp columns, so it is parsed first."""

    def resolved_with(self, http_mock, community, published):
        """Resolve a public Note with this `published`."""
        document = resolvable(public_note(), community, published=published)
        serve_remote_object(http_mock, URI, document)
        return resolve_remote_post_from_search(URI)

    @pytest.mark.parametrize('published', ['not a timestamp', '', 5, [], {},
                                           '2024-13-45T99:99:99Z', None, True])
    def test_a_published_that_is_not_a_timestamp_is_ignored(
            self, app, peer_author, http_mock, published):
        """Given to the column as it is, it would be a DataError at commit, after the post was already stored."""
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = self.resolved_with(http_mock, community, published)

        assert isinstance(result, Post)
        assert result.posted_at is not None
        assert result.last_active is not None

    def test_the_post_is_stored_once_and_whole(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = self.resolved_with(http_mock, community, 'not a timestamp')

        assert Post.query.filter_by(ap_id=URI).count() == 1
        assert Post.query.filter_by(ap_id=URI).one().id == result.id

    def test_an_offset_is_converted_to_utc(self, app, peer_author, http_mock):
        """PostgreSQL would drop the offset, and `last_active` orders a community's listings."""
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = self.resolved_with(http_mock, community, '2024-01-01T00:00:00+05:00')

        assert result.posted_at == datetime(2023, 12, 31, 19, 0)
        assert result.last_active == datetime(2023, 12, 31, 19, 0)

    def test_a_negative_offset_moves_the_other_way(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = self.resolved_with(http_mock, community, '2024-01-01T00:00:00-05:00')

        assert result.posted_at == datetime(2024, 1, 1, 5, 0)
