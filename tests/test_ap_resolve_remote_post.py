"""`resolve_remote_post` (app/activitypub/util.py), which the inbox uses when the object of an Announce is only a url.
It checks the hosts, fetches the url, and hands the document to `create_resolved_object`.

The object must be on the announcing community's host. Two things lift that rule: a host named in the source, and the
caller's `nodebb=True`. Each has a class below in which it is the only thing that lets the call through.

create_post commits, so that a Post exists does not show what was returned: the tests check the returned object or its
contents.
"""

import pytest

from app.activitypub.util import resolve_remote_post
from app.models import Post
from tests.factories import (AS_PUBLIC_URI, PEER_OBJECT_HOST, PEER_OBJECT_URI, make_community,
                             make_site, note_document, resolvable_remote_author,
                             seed_community_owner, serve_remote_object)

URI = PEER_OBJECT_URI
AUTHOR_URI = f'https://{PEER_OBJECT_HOST}/users/alice'

pytestmark = pytest.mark.usefixtures('no_real_sleeping')


@pytest.fixture
def peer_author(db_session):
    """The instance and remote user the document is attributed to, stored so that finding the author makes no request.
    """
    make_site()
    instance = seed_community_owner(PEER_OBJECT_HOST)
    return resolvable_remote_author(instance, 'alice')


def public_note(attributed_to=AUTHOR_URI):
    """The served document. Without a public `to`, create_post would refuse it for a reason that has nothing to do
    with these tests.
    """
    return note_document(attributed_to=attributed_to, uri=URI, fields={'to': [AS_PUBLIC_URI]})


def resolved_post(community, uri=URI, nodebb=False):
    return resolve_remote_post(uri, community, None, False, nodebb=nodebb)


class TestSameHostAnnounce:
    """The ordinary case: the community announces a post on its own host."""

    def test_a_post_on_the_announcing_communitys_own_host_is_created(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, public_note())

        result = resolved_post(community)

        assert result.ap_id == URI


class TestOvoSt:
    """One hostname, written into the source, is exempt from the same-host rule."""

    def test_an_ovo_st_community_may_announce_a_post_hosted_elsewhere(self, app, peer_author, http_mock):
        community = make_community('news', host='ovo.st')
        serve_remote_object(http_mock, URI, public_note())

        result = resolved_post(community)

        assert result.ap_id == URI


class TestNodebbBypass:
    """`nodebb=True` waives the same-host rule. NodeBB's reply fetch passes it."""

    def test_nodebb_true_lets_a_cross_host_post_through(self, app, peer_author, http_mock):
        community = make_community('news', host='forum.example')
        serve_remote_object(http_mock, URI, public_note())

        result = resolved_post(community, nodebb=True)

        assert result.ap_id == URI


class TestGateRefusal:
    """No route is registered, so a fetch would fail the test."""

    def test_a_cross_host_announce_returns_none_and_writes_nothing(self, app, peer_author):
        community = make_community('news', host='forum.example')

        assert resolved_post(community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestRawNetlocComparison:
    """Hosts are compared, so a capital or an explicit port makes no difference. A url that urlparse refuses has no
    host, and is refused before anything is compared.
    """

    def test_a_case_difference_in_the_announce_host_is_created(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST.capitalize())
        serve_remote_object(http_mock, URI, public_note())

        assert resolved_post(community).ap_id == URI

    def test_an_explicit_default_port_on_the_announce_host_is_created(self, app, peer_author, http_mock):
        community = make_community('news', host=f'{PEER_OBJECT_HOST}:443')
        serve_remote_object(http_mock, URI, public_note())

        assert resolved_post(community).ap_id == URI

    def test_an_object_uri_urlparse_rejects_is_refused_without_raising(self, app, peer_author):
        community = make_community('news', host=PEER_OBJECT_HOST)

        assert resolved_post(community, uri='https://[broken/post/1') is None


class TestFetchReturnsNone:
    """remote_object_to_json returns None for every failure."""

    def test_a_404_at_the_post_uri_returns_none(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, {'error': 'gone'}, status=404)

        assert resolved_post(community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0

    def test_an_unparseable_body_at_the_post_uri_returns_none(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, content=b'not json')

        assert resolved_post(community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestFetchReturnsFalsyButNotNone:
    """`{}` is a JSON object, so remote_object_to_json returns it. It has no author, and nothing may be created from
    it.
    """

    def test_an_empty_json_document_returns_none(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, {})

        assert resolved_post(community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0


class TestDelegation:
    """What create_resolved_object returns is returned unchanged, whether that is a row or None. The row is compared
    by primary key, because it is written whether or not it is returned.
    """

    def test_the_object_returned_is_the_row_that_was_written(self, app, peer_author, http_mock):
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI, public_note())

        result = resolved_post(community)

        assert result.id == Post.query.filter_by(ap_id=URI).one().id
        assert result.community_id == community.id
        assert result.user_id == peer_author.id

    def test_a_none_from_create_resolved_object_is_returned_unchanged(self, app, peer_author, http_mock):
        """create_resolved_object refuses an author on another host than the document's."""
        community = make_community('news', host=PEER_OBJECT_HOST)
        serve_remote_object(http_mock, URI,
                            public_note('https://elsewhere.example/users/mallory'))

        assert resolved_post(community) is None
        assert Post.query.filter_by(ap_id=URI).count() == 0
