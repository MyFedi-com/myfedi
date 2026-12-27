"""`create_resolved_object` turns an already fetched remote document into a Post or PostReply.

It finds the author in `attributedTo`, refuses one on another host than the document's, and then creates the
row, or updates it when the document carries `updated`. Its callers each derive `uri_domain` in their own
way, so it is called directly here.

Assertions are on what a path wrote, or on a side effect. Identity and row count often cannot tell the paths
apart: `new_post` answers a duplicate ap_id with the existing row, and `create_post` returns None for an
exception as it does for a refusal.
"""

from datetime import datetime

import pytest

from app import db
from app.activitypub import util
from app.activitypub.util import create_resolved_object
from app.models import ActivityPubLog, BannedInstances, CommunityBan, Post, PostReply
from tests.factories import (AS_PUBLIC_URI, PEER_OBJECT_HOST, PEER_OBJECT_URI, make_community,
                             make_post, make_post_reply, make_site, note_document,
                             resolvable_remote_author, seed_community_owner)

URI = PEER_OBJECT_URI
AUTHOR_URI = f'https://{PEER_OBJECT_HOST}/users/alice'
OTHER_HOST_AUTHOR = 'https://elsewhere.example/users/mallory'


@pytest.fixture
def peer_author(db_session):
    """The Instance and remote User the accepted documents are attributed to, so `find_actor_or_create` finds
    the author instead of fetching it. No test here registers a route, so any fetch fails the test.
    """
    make_site()
    instance = seed_community_owner(PEER_OBJECT_HOST)
    return resolvable_remote_author(instance, 'alice')


def public_note(attributed_to=AUTHOR_URI):
    """The document handed to the function. Without the public `to` it would count as a direct message, and
    `create_post` would refuse it.
    """
    return note_document(attributed_to=attributed_to, uri=URI,
                         fields={'to': [AS_PUBLIC_URI]})


def resolved(post_data, community, uri_domain=PEER_OBJECT_HOST):
    """Calls the function without an announce id, and without storing the activity."""
    return create_resolved_object(URI, post_data, uri_domain, community, None, False)


class TestAttributedToIsAString:
    def test_a_string_author_on_the_uris_host_is_written(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note(), community)

        assert result.id == Post.query.filter_by(ap_id=URI).one().id
        assert result.user_id == peer_author.id


class TestAttributedToIsAListOfOneUsableElement:
    def test_a_person_dict_with_a_string_id_is_used(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note([{'type': 'Person', 'id': AUTHOR_URI}]), community)

        assert result.user_id == peer_author.id

    def test_a_bare_string_element_is_used(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note([AUTHOR_URI]), community)

        assert result.user_id == peer_author.id


class TestTheBreakIsAsymmetric:
    """The first Person object ends the search, whether or not it gave a usable author. An object of another
    type does not.
    """

    def test_a_person_dict_ends_the_search_even_when_it_yields_nothing(self, app, peer_author):
        """The Person's `id` is not a string, so there is no author, although the next element is a good one."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Person', 'id': {'nested': 'not a string'}}, AUTHOR_URI]

        assert resolved(public_note(attributed_to), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_person_dict_on_another_host_ends_the_search_too(self, app, peer_author):
        """An author on another host is not rescued by a second one on the right host."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Person', 'id': OTHER_HOST_AUTHOR}, AUTHOR_URI]

        assert resolved(public_note(attributed_to), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_non_person_dict_does_not_end_the_search(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Service', 'id': OTHER_HOST_AUTHOR}, AUTHOR_URI]

        result = resolved(public_note(attributed_to), community)

        assert result.user_id == peer_author.id

    def test_a_bare_person_object_is_used(self, app, peer_author):
        """One embedded object is ordinary ActivityStreams; it is read as a list of one."""
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note({'type': 'Person', 'id': AUTHOR_URI}), community)

        assert result.user_id == peer_author.id


class TestTheWalkYieldsNoAuthor:
    """Without an author there is no host to compare, so the document is refused."""

    def test_no_attributed_to_key_at_all_refuses(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = note_document(uri=URI, fields={'to': [AS_PUBLIC_URI]})
        del document['attributedTo']

        assert resolved(document, community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_list_of_neither_shape_runs_off_the_end_and_refuses(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        attributed_to = [{'type': 'Service', 'id': OTHER_HOST_AUTHOR}, 42, None]

        assert resolved(public_note(attributed_to), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_an_empty_list_refuses(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        assert resolved(public_note([]), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestTheDomainGate:
    """The check against impersonation: the stated author must be on the host the document was served from."""

    def test_an_author_on_another_host_is_refused(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        assert resolved(public_note(OTHER_HOST_AUTHOR), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


def author_lookup_spy(monkeypatch, user):
    """Stands in for `find_actor_or_create`: returns `user` and records the urls asked for. Being asked at all
    means the host check let the document through.
    """
    asked = []

    def lookup(actor, *args, **kwargs):
        asked.append(actor)
        return user

    monkeypatch.setattr(util, 'find_actor_or_create', lookup)
    return asked


class TestRawNetlocComparison:
    """Both sides are compared as hosts, so capitals, a port or userinfo do not matter. `uri_domain` comes from
    the caller as an authority; its plain host goes into the activity id made here.

    The port and userinfo tests double the author lookup, which goes by the exact url and would fetch that
    spelling.
    """

    def test_a_lowercased_uri_domain_against_a_mixed_case_author_is_created(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        mixed_case_author = f'https://{PEER_OBJECT_HOST.capitalize()}/users/alice'

        assert resolved(public_note(mixed_case_author), community).ap_id == URI

    def test_an_explicit_default_port_on_the_author_is_created(self, app, peer_author, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        ported_author = f'https://{PEER_OBJECT_HOST}:443/users/alice'

        passed_the_gate = author_lookup_spy(monkeypatch, peer_author)

        assert resolved(public_note(ported_author), community).ap_id == URI
        assert passed_the_gate == [ported_author]

    def test_userinfo_in_the_author_uri_is_created(self, app, peer_author, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        userinfo_author = f'https://alice@{PEER_OBJECT_HOST}/users/alice'

        passed_the_gate = author_lookup_spy(monkeypatch, peer_author)

        assert resolved(public_note(userinfo_author), community).ap_id == URI
        assert passed_the_gate == [userinfo_author]

    def test_a_ported_mixed_case_uri_domain_is_stripped_into_the_synthesised_id(
            self, app, peer_author, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        seen = []
        real_create_post = util.create_post

        def spy(store_ap_json, community, request_json, user, announce_id=None):
            seen.append(request_json['id'])
            return real_create_post(store_ap_json, community, request_json, user, announce_id)

        monkeypatch.setattr(util, 'create_post', spy)

        assert resolved(public_note(), community, uri_domain=f'{PEER_OBJECT_HOST.capitalize()}:443').ap_id == URI
        assert seen[0].startswith(f'https://{PEER_OBJECT_HOST}/activities/create/')

    def test_an_author_uri_urlparse_rejects_is_refused_without_raising(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        assert resolved(public_note('https://[broken/users/alice'), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_an_unparseable_uri_domain_does_not_match_an_unparseable_author(
            self, app, peer_author, monkeypatch):
        """Both sides read as '', and two failed parses must not agree. The lookup would accept anything, so
        only the host check can refuse.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        passed_the_gate = author_lookup_spy(monkeypatch, peer_author)

        assert resolved(public_note('https://[broken/users/alice'), community, uri_domain='[broken') is None
        assert passed_the_gate == []


class TestTheUserOperand:
    """The author is the public collection's url, which `validate_remote_actor` refuses by name and which a peer
    can really send. `uri_domain` matches it, so the host check passes.

    The return value alone proves nothing: `create_post` also returns None, after swallowing the exception a
    None user causes. But it logs a failure then, so an empty log shows it was never reached.
    """

    def test_an_unresolvable_author_returns_none_without_reaching_create_post(
            self, app, peer_author, monkeypatch):
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note(AS_PUBLIC_URI), community, uri_domain='www.w3.org')

        assert result is None
        assert Post.query.filter_by(ap_id=URI).count() == 0
        assert ActivityPubLog.query.count() == 0


class TestAnAuthorThatIsNotAUser:
    """A peer can attribute a document to a Group, as a relayed PeerTube video was. The posting checks read
    fields only a User has, so such a document is refused before them.
    """

    def test_a_post_attributed_to_a_community_is_refused(self, app, peer_author, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        author_lookup_spy(monkeypatch, community)

        assert resolved(public_note(), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_reply_attributed_to_a_community_is_refused(self, app, peer_author, monkeypatch):
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)
        author_lookup_spy(monkeypatch, community)

        assert resolved(reply_note(), community) is None
        assert PostReply.query.filter_by(ap_id=URI).count() == 0


class TestTheCommunityOperand:
    """`find_community` returns None for a community this instance does not know, and the alpha API passes that
    on.
    """

    def test_no_community_returns_none(self, app, peer_author):
        assert resolved(public_note(), None) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestPostDataOperandIsDead:
    """An empty document has no author, so the host check refuses it before `post_data` is looked at: that
    operand never decides. Without a `uri_domain` both hosts are missing, which must not count as a match.
    """

    def test_a_none_uri_domain_and_an_empty_document_are_refused(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        assert resolved({}, community, uri_domain=None) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


PARENT_URI = f'https://{PEER_OBJECT_HOST}/objects/parent'
PUBLISHED = '2024-01-01T00:00:00Z'
PUBLISHED_AS_DATETIME = datetime(2024, 1, 1, 0, 0)


def reply_note(in_reply_to=PARENT_URI, **fields):
    """A document that takes the reply branch: public, with an `inReplyTo`."""
    document = public_note()
    document['inReplyTo'] = in_reply_to
    document.update(fields)
    return document


def parent_post(community, author):
    """The Post a reply document's `inReplyTo` names."""
    return make_post(community, author, ap_id=PARENT_URI)


class TestTheCreateUpdateDispatch:
    """A document with `updated` updates the row it names, or creates it when there is none."""

    def test_an_update_for_a_post_that_exists_updates_it_in_place(self, app, peer_author):
        """The body is what tells an update from a create here: `new_post` would return the existing row
        unchanged, with the same id and the same count.
        """
        community = make_community('news', host=PEER_OBJECT_HOST)
        existing = make_post(community, peer_author, ap_id=URI, title='the old title',
                             microblog=True)
        document = public_note()
        document['content'] = 'the new body'
        document['updated'] = PUBLISHED

        result = resolved(document, community)

        assert result.id == existing.id
        assert Post.query.filter_by(ap_id=URI).count() == 1
        assert 'the new body' in result.body_html

    def test_an_update_for_a_post_that_does_not_exist_falls_back_to_create(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = public_note()
        document['updated'] = PUBLISHED

        result = resolved(document, community)

        assert result.id == Post.query.filter_by(ap_id=URI).one().id
        assert result.user_id == peer_author.id

    def test_an_update_for_a_reply_that_exists_updates_it_in_place(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = parent_post(community, peer_author)
        existing = make_post_reply(post, peer_author)
        existing.ap_id = URI
        db.session.commit()
        document = reply_note(updated=PUBLISHED)

        result = resolved(document, community)

        assert result.id == existing.id
        assert PostReply.query.filter_by(ap_id=URI).count() == 1

    def test_an_update_for_a_reply_that_does_not_exist_falls_back_to_create(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)
        document = reply_note(updated=PUBLISHED)

        result = resolved(document, community)

        assert result.id == PostReply.query.filter_by(ap_id=URI).one().id


class TestAnUpdateMustComeFromTheOwner:
    """A stored post or reply is rewritten only when the document's author owns it, as for an Update through the
    inbox. Being on the same host is not enough.
    """

    def test_a_post_owned_by_someone_else_is_not_rewritten(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        owner = resolvable_remote_author(peer_author.instance, 'bob')
        existing = make_post(community, owner, ap_id=URI, title='the old title', microblog=True)
        old_body = existing.body_html
        document = public_note()
        document['content'] = 'the new body'
        document['updated'] = PUBLISHED

        result = resolved(document, community)

        assert result is None
        assert db.session.get(Post, existing.id).body_html == old_body

    def test_a_reply_owned_by_someone_else_is_not_rewritten(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        owner = resolvable_remote_author(peer_author.instance, 'bob')
        post = parent_post(community, owner)
        existing = make_post_reply(post, owner)
        existing.ap_id = URI
        db.session.commit()
        old_body = existing.body
        document = reply_note(updated=PUBLISHED, content='the new body')

        result = resolved(document, community)

        assert result is None
        assert db.session.get(PostReply, existing.id).body == old_body


class TestTheInReplyToSplit:
    """An `inReplyTo` that is present but empty makes a post, not a reply."""

    def test_an_empty_string_in_reply_to_becomes_a_post(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(reply_note(in_reply_to=''), community)

        assert isinstance(result, Post)
        assert PostReply.query.filter_by(ap_id=URI).count() == 0

    def test_a_null_in_reply_to_becomes_a_post(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(reply_note(in_reply_to=None), community)

        assert isinstance(result, Post)
        assert PostReply.query.filter_by(ap_id=URI).count() == 0


class TestThePostedAtEnrichment:
    """`published` sets the time on the new row. A post takes it as its own `last_active`; a reply gives it to
    its parent post's.
    """

    def test_a_published_value_lands_on_the_post_and_its_last_active(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': PUBLISHED}, community)

        assert result.posted_at == PUBLISHED_AS_DATETIME
        assert result.last_active == PUBLISHED_AS_DATETIME

    def test_a_published_value_lands_on_the_reply_and_on_its_parents_last_active(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = parent_post(community, peer_author)

        result = resolved(reply_note(published=PUBLISHED), community)

        assert result.posted_at == PUBLISHED_AS_DATETIME
        assert result.post.id == post.id
        assert result.post.last_active == PUBLISHED_AS_DATETIME

    def test_without_published_the_row_keeps_the_time_it_was_created(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note(), community)

        assert result.posted_at is not None
        assert result.posted_at != PUBLISHED_AS_DATETIME


class TestAPublishedOffsetIsConvertedNotDiscarded:
    """The column has no time zone and Postgres drops an offset instead of converting it. So `published` is
    converted to UTC first; otherwise a post from a peer in another time zone would have the wrong time, and
    so would `last_active`, which orders listings.
    """

    def test_a_five_hour_offset_is_converted_to_utc(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': '2024-01-01T00:00:00+05:00'}, community)

        assert result.posted_at == datetime(2023, 12, 31, 19, 0)
        assert result.posted_at != datetime(2024, 1, 1, 0, 0)

    def test_a_utc_offset_is_unchanged(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': '2024-01-01T00:00:00+00:00'}, community)

        assert result.posted_at == datetime(2024, 1, 1, 0, 0)

    def test_the_last_active_it_orders_listings_by_moves_with_it(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': '2024-01-01T00:00:00+05:00'}, community)

        assert result.last_active == datetime(2023, 12, 31, 19, 0)


class TestAPublishedValueTheColumnCannotStore:
    """A `published` that is no timestamp is ignored. The row is committed before the time is set, so an
    exception there would leave a half-applied activity.
    """

    @pytest.mark.parametrize('published', ['not a timestamp', '', 5, [], {},
                                           '2024-13-45T99:99:99Z', None])
    def test_a_junk_published_is_ignored_rather_than_raising(self, app, peer_author,
                                                            published):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': published}, community)

        assert result is not None
        assert result.posted_at is not None
        assert result.posted_at != PUBLISHED_AS_DATETIME

    def test_the_post_is_created_once_and_completely(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note() | {'published': 'not a timestamp'}, community)

        assert Post.query.filter_by(ap_id=URI).count() == 1
        assert Post.query.filter_by(ap_id=URI).one().id == result.id
        assert result.last_active is not None

    @pytest.mark.parametrize('published', ['not a timestamp', 5, None])
    def test_a_junk_published_on_a_REPLY_is_ignored_too(self, app, peer_author,
                                                        published):
        """The reply branch has its own copy of this code, and it also writes to the parent post."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = parent_post(community, peer_author)
        before = post.last_active

        result = resolved(reply_note(published=published), community)

        assert isinstance(result, PostReply)
        assert result.posted_at is not None
        # `create_post_reply` moves the parent's `last_active` to now by itself, so it may have changed; it must
        # not have changed to the document's time.
        assert result.post.last_active >= before
        assert result.post.last_active != PUBLISHED_AS_DATETIME

    def test_a_replys_offset_is_converted_on_the_reply_and_the_parent(
            self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)

        result = resolved(reply_note(published='2024-01-01T00:00:00+05:00'), community)

        assert result.posted_at == datetime(2023, 12, 31, 19, 0)
        assert result.post.last_active == datetime(2023, 12, 31, 19, 0)


class TestTheHelpersReturningFalsy:
    """Without `to` or `cc` a document counts as a direct message, which `create_post` and `create_post_reply`
    refuse with None. The time is then not set on a row that does not exist.
    """

    def test_a_refused_post_returns_none_and_writes_nothing(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        document = note_document(attributed_to=AUTHOR_URI, uri=URI)

        assert resolved(document | {'published': PUBLISHED}, community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_refused_reply_returns_none_and_writes_nothing(self, app, peer_author, monkeypatch):
        """The log says why: None alone could also be an exception swallowed in `create_post_reply`."""
        monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)
        document = note_document(attributed_to=AUTHOR_URI, uri=URI)
        document['inReplyTo'] = PARENT_URI

        assert resolved(document | {'published': PUBLISHED}, community) is None
        assert PostReply.query.filter_by(ap_id=URI).count() == 0
        assert ActivityPubLog.query.one().exception_message == 'Non-public reply refused: direct'


class TestTheReplyCreatePathWorks:
    """The activity made up here has no `type`, so `new_reply` must not count on one: the exception would be
    swallowed, and every resolved reply would silently be lost.
    """

    def test_a_public_reply_is_created(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = parent_post(community, peer_author)

        result = resolved(reply_note(), community)

        assert result.id == PostReply.query.filter_by(ap_id=URI).one().id
        assert result.post_id == post.id
        assert result.user_id == peer_author.id

    def test_the_reply_carries_the_documents_body(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)
        document = reply_note()
        document['content'] = 'the reply body'

        result = resolved(document, community)

        assert 'the reply body' in result.body_html

    def test_the_post_path_survives_the_same_missing_key(self, app, peer_author):
        """`new_post` reads the same activity without a `type`."""
        community = make_community('news', host=PEER_OBJECT_HOST)

        result = resolved(public_note(), community)

        assert result.id == Post.query.filter_by(ap_id=URI).one().id


class TestTheInboundCreateGate:
    """Fetched content passes the same checks as an inbound Create: `can_create_post` or
    `can_create_post_reply`, which cover bans of the instance and of the author, here and in the community.
    """

    def test_a_post_by_an_author_banned_from_the_community_is_not_stored(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        db.session.add(CommunityBan(community_id=community.id, user_id=peer_author.id))
        db.session.commit()

        assert resolved(public_note(), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_post_by_an_author_banned_from_posting_is_not_stored(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        peer_author.ban_posts = True
        db.session.commit()

        assert resolved(public_note(), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_post_from_a_banned_instance_is_not_stored(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        db.session.add(BannedInstances(domain=PEER_OBJECT_HOST))
        db.session.commit()

        assert resolved(public_note(), community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_a_reply_by_an_author_banned_from_commenting_is_not_stored(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        parent_post(community, peer_author)
        peer_author.ban_comments = True
        db.session.commit()

        assert resolved(reply_note(), community) is None
        assert PostReply.query.filter_by(ap_id=URI).count() == 0

    def test_an_update_by_an_author_banned_from_the_community_is_not_applied(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)
        post = make_post(community, peer_author, ap_id=URI)
        post.body = 'original'
        db.session.add(CommunityBan(community_id=community.id, user_id=peer_author.id))
        db.session.commit()
        document = public_note()
        document['updated'] = '2026-01-01T00:00:00Z'
        document['content'] = 'rewritten'

        assert resolved(document, community) is None
        assert db.session.get(Post, post.id).body == 'original'
