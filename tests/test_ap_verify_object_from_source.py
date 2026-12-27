"""verify_object_from_source (app/activitypub/util.py) decides whether an object that an activity names only by its
URI really belongs to the announcing peer. It returns (request_json, None) with the fetched document in place of the
URI, or (None, reason). The refusal tests assert the reason, which is what the caller logs and what tells one check
from another.

It compares hosts twice: guard 1, before the fetch, sets the object URI's host against the actor's; guard 2, after it,
against the host of the document's `attributedTo`. A test of guard 1 registers no route, and `block_outbound_http`
turns any request into an error, so a passing test proves that nothing was fetched.

A 401 is retried with a signature, in the other format too if that is refused, for which a test needs the key that
`seed_signing_site` creates; there is no Site row otherwise.
"""
from unittest.mock import Mock

import httpx
import json
import pytest

import time
from types import SimpleNamespace

from app.activitypub.util import verify_object_from_source
from app.activitypub.fetch import OBJECT_MAX_BYTES
from app.utils import get_request_capped
from tests.factories import (PEER_ACTOR_URI, PEER_OBJECT_HOST, PEER_OBJECT_URI,
                             announce_activity, note_document, seed_signing_site)

HOST = PEER_OBJECT_HOST
ACTOR = PEER_ACTOR_URI
URI = PEER_OBJECT_URI
OTHER_HOST = 'attacker.example'

# `urlparse` raises ValueError for this unclosed IPv6 bracket, and `host_of` turns that into ''
UNPARSEABLE = 'https://[oops/u/mallory'

NO_HOST = 'the object URI has no host'
ACTOR_MISMATCH = 'the announcing actor is on a different host than the object URI'
FETCH_FAILED = 'the object could not be fetched'
NOT_JSON = f'the object response was not JSON: {URI} answered with 8 bytes of something else'
NOT_AN_OBJECT = 'the fetched object is not a JSON object'
DEEP = b'[' * 100000 + b']' * 100000
DEEP_NOT_JSON = NOT_JSON.replace('8 bytes', '200000 bytes')
SIGNED_FETCH_FAILED = 'the object could not be fetched with a signed request'
SIGNED_NOT_JSON = f'the signed object response was not JSON: {URI} answered with 8 bytes of something else'
NO_SIGNING_SITE = 'the object needs a signed fetch and there is no instance key to sign it'
MISSING_KEYS = 'the fetched object has no id, type or attributedTo'
UNUSABLE_ATTRIBUTED_TO = 'the fetched object has an attributedTo of an unusable type'
ATTRIBUTED_ELSEWHERE = 'the fetched object is attributed to a different host than its URI'
TOO_BIG = 'the object response was over the size or time limit'
SIGNED_TOO_BIG = 'the signed object response was over the size or time limit'

pytestmark = pytest.mark.usefixtures('no_real_sleeping')


class TestSuccessfulVerification:

    def test_a_same_host_object_attributed_to_that_host_replaces_the_object(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document())
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert result['object'] == note_document()
        assert result['actor'] == ACTOR


class TestPreFetchHostComparison:

    def test_an_object_uri_with_no_host_refuses_without_fetching(self, app, db_session):
        request_json = announce_activity(object_uri='objects/1')

        assert verify_object_from_source(request_json) == (None, NO_HOST)
        assert request_json['object'] == 'objects/1'

    def test_an_object_uri_that_will_not_parse_refuses_without_fetching(self, app, db_session):
        request_json = announce_activity(object_uri=UNPARSEABLE)

        assert verify_object_from_source(request_json) == (None, NO_HOST)
        assert request_json['object'] == UNPARSEABLE

    def test_an_actor_on_a_different_host_refuses_without_fetching(self, app, db_session):
        request_json = announce_activity(actor=f'https://{OTHER_HOST}/u/mallory')

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)
        assert request_json['object'] == URI

    def test_an_actor_that_will_not_parse_refuses_without_fetching(self, app, db_session):
        """An actor that can't be parsed has the host '', which must not match anything."""
        request_json = announce_activity(actor=UNPARSEABLE)

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)
        assert request_json['object'] == URI


class TestPostFetchHostComparison:
    """The actor and the object share a host here, so only the fetched document can cause a refusal."""

    def test_a_document_attributed_to_a_different_host_refuses(self, app, db_session, http_mock):
        """The peer names a URI on its own host, but the document found there claims to belong to someone else."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=f'https://{OTHER_HOST}/u/mallory'))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)
        assert request_json['object'] == URI

    def test_a_document_with_an_empty_attributed_to_string_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to=''))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_document_whose_attributed_to_will_not_parse_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to=UNPARSEABLE))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)


class TestRequiredKeys:
    """A document must have an `id`, a `type` and an `attributedTo`."""

    def test_a_document_without_id_refuses(self, app, db_session, http_mock):
        document = note_document()
        del document['id']
        http_mock.get(URI).respond(200, json=document)
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, MISSING_KEYS)
        assert request_json['object'] == URI

    def test_a_document_without_type_refuses(self, app, db_session, http_mock):
        document = note_document()
        del document['type']
        http_mock.get(URI).respond(200, json=document)

        assert verify_object_from_source(announce_activity()) == (None, MISSING_KEYS)

    def test_a_document_without_attributed_to_refuses(self, app, db_session, http_mock):
        document = note_document()
        del document['attributedTo']
        http_mock.get(URI).respond(200, json=document)

        assert verify_object_from_source(announce_activity()) == (None, MISSING_KEYS)


class TestAttributedToShapes:
    """`attributedTo` may be a string, a dict with an `id`, or a list, whose first string or first Person decides.
    Anything else is refused with a reason of its own.
    """

    def test_a_dict_with_an_id_matches_on_that_ids_host(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to={'type': 'Person', 'id': ACTOR}))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_dict_with_an_id_on_another_host_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to={'type': 'Person', 'id': f'https://{OTHER_HOST}/u/mallory'}))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_dict_without_an_id_refuses_as_an_unusable_shape(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to={'type': 'Person', 'name': 'alice'}))

        assert verify_object_from_source(announce_activity()) == (None, UNUSABLE_ATTRIBUTED_TO)

    def test_a_list_matches_on_the_first_string(self, app, db_session, http_mock):
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to=[ACTOR, f'https://{OTHER_HOST}/u/mallory']))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_list_whose_first_string_is_on_another_host_refuses(self, app, db_session, http_mock):
        """A match later in the list must not rescue the first entry."""
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to=[f'https://{OTHER_HOST}/u/mallory', ACTOR]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_list_matches_on_the_first_person_dicts_id(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[
            {'type': 'Group', 'id': f'https://{OTHER_HOST}/c/news'},
            {'type': 'Person', 'id': ACTOR},
        ]))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_person_dict_whose_id_is_not_a_string_refuses(self, app, db_session, http_mock):
        """The first Person decides even when its id is unusable; the good entry behind it is not looked at."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[
            {'type': 'Person', 'id': 12345},
            ACTOR,
        ]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_an_empty_list_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_an_integer_attributed_to_refuses_as_an_unusable_shape(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json=note_document(attributed_to=12345))

        assert verify_object_from_source(announce_activity()) == (None, UNUSABLE_ATTRIBUTED_TO)


class TestHostRatherThanAuthority:
    """The guards compare hosts, not `netloc`, which also holds the port and the userinfo. A peer that gives its port
    in one URL and not in another is still the same peer.
    """

    def test_a_port_only_on_the_object_uri_is_accepted(self, app, db_session, http_mock):
        uri = f'https://{HOST}:8443/objects/1'
        http_mock.get(uri).respond(200, json=note_document(uri=uri))
        request_json = announce_activity(object_uri=uri)

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert request_json['object'] == note_document(uri=uri)

    def test_a_port_absent_only_from_attributed_to_is_accepted(self, app, db_session, http_mock):
        uri = f'https://{HOST}:8443/objects/1'
        http_mock.get(uri).respond(200, json=note_document(attributed_to=ACTOR, uri=uri))
        request_json = announce_activity(object_uri=uri, actor=f'https://{HOST}:8443/u/alice')

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert request_json['object'] == note_document(attributed_to=ACTOR, uri=uri)

    def test_userinfo_naming_the_peer_does_not_make_a_rival_host_pass(self, app, db_session):
        """The host of `https://remote.example@attacker.example/` is attacker.example, whatever stands before the `@`.
        """
        request_json = announce_activity(object_uri=f'https://{HOST}@{OTHER_HOST}/objects/1')

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)


class TestFetchOutcomes:
    """What can go wrong with the fetch. Each failure has its own reason, and the URI in the activity is left as it
    was.
    """

    def test_an_unparseable_200_body_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'not json', headers={'content-type': 'application/json'})
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, NOT_JSON)
        assert request_json['object'] == URI

    def test_a_404_refuses_and_names_the_status(self, app, db_session, http_mock):
        http_mock.get(URI).respond(404, json=note_document())

        assert verify_object_from_source(announce_activity()) == (None, 'the object fetch returned HTTP 404')

    def test_a_401_retries_with_a_signed_request_and_uses_its_body(self, app, db_session, http_mock):
        """respx answers both requests from one route, in order. The marker in the signed answer shows which of the
        two was used.
        """
        seed_signing_site()
        signed_document = dict(note_document(), content='signed only')
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.Response(200, json=signed_document),
        ])
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert request_json['object'] == signed_document

    def test_an_unparseable_signed_body_refuses(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.Response(200, content=b'not json', headers={'content-type': 'application/json'}),
        ])

        assert verify_object_from_source(announce_activity()) == (None, SIGNED_NOT_JSON)

    def test_a_401_with_no_site_row_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(401)
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, NO_SIGNING_SITE)
        assert request_json['object'] == URI

    def test_a_signed_fetch_failure_refuses_without_a_retry(self, app, db_session, http_mock, monkeypatch):
        """Inbox processing never sleeps and asks again: one 401 and one failed signed fetch make two requests."""
        sleeps = Mock()
        monkeypatch.setattr('time.sleep', sleeps)
        monkeypatch.setattr('app.utils.sleep', sleeps)
        seed_signing_site()
        route = http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.ConnectError('boom'),
            httpx.Response(200, json=note_document()),
        ])
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, SIGNED_FETCH_FAILED)
        assert route.call_count == 2
        sleeps.assert_not_called()
        assert request_json['object'] == URI

    def test_a_transport_failure_makes_one_request_and_refuses(self, app, db_session, http_mock, monkeypatch):
        sleeps = Mock()
        monkeypatch.setattr('time.sleep', sleeps)
        monkeypatch.setattr('app.utils.sleep', sleeps)
        route = http_mock.get(URI).mock(side_effect=[
            httpx.ConnectError('boom'),
            httpx.Response(200, json=note_document()),
        ])
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, FETCH_FAILED)
        assert route.call_count == 1
        sleeps.assert_not_called()
        assert request_json['object'] == URI

    def test_a_read_error_makes_one_request_and_refuses(self, app, db_session, http_mock, monkeypatch):
        sleeps = Mock()
        monkeypatch.setattr('time.sleep', sleeps)
        monkeypatch.setattr('app.utils.sleep', sleeps)
        route = http_mock.get(URI).mock(side_effect=[httpx.ReadError('boom'), httpx.Response(200, json=note_document())])

        assert verify_object_from_source(announce_activity()) == (None, FETCH_FAILED)
        assert route.call_count == 1
        sleeps.assert_not_called()

    @pytest.mark.parametrize('error', [httpx.InvalidURL('bad url'), ValueError('bad value'), httpx.StreamError('stream')])
    def test_a_non_http_error_from_the_client_is_normalised_and_refused(self, app, db_session, monkeypatch, error):
        """None of these is an `httpx.HTTPError`, the only kind the caller catches, so `get_request_capped` has to
        convert them.
        """
        def boom(*args, **kwargs):
            raise error
        monkeypatch.setattr('app.utils.httpx_client.stream', boom)

        with pytest.raises(httpx.HTTPError):
            get_request_capped(URI, OBJECT_MAX_BYTES)
        assert verify_object_from_source(announce_activity()) == (None, FETCH_FAILED)

    @pytest.mark.parametrize('body', ['"just a string"', '[1, 2]', '42', 'null'])
    def test_a_non_object_json_response_refuses_rather_than_raising(self, app, db_session, http_mock, body):
        http_mock.get(URI).respond(200, content=body.encode(), headers={'content-type': 'application/json'})
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, 'the fetched object is not a JSON object')
        assert request_json['object'] == URI


def _endless(pulled):
    while True:
        pulled.append(1)
        yield b' ' * 65536


class TestCappedFetch:
    """A huge or slow body is cut off rather than read into memory, for the signed fetch as well as the unsigned one."""

    def test_a_huge_unsigned_body_is_refused_unbuffered(self, app, db_session, http_mock):
        pulled = []
        http_mock.get(URI).respond(200, content=_endless(pulled))

        assert verify_object_from_source(announce_activity()) == (None, TOO_BIG)
        assert len(pulled) * 65536 <= OBJECT_MAX_BYTES + 65536

    def test_a_huge_signed_body_is_refused_unbuffered(self, app, db_session, http_mock):
        seed_signing_site()
        pulled = []
        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=_endless(pulled))])

        assert verify_object_from_source(announce_activity()) == (None, SIGNED_TOO_BIG)
        assert len(pulled) * 65536 <= OBJECT_MAX_BYTES + 65536

    def test_a_slow_signed_body_is_cut_at_the_wall_clock(self, app, db_session, http_mock, monkeypatch):
        seed_signing_site()
        now = [1000.0]
        for module in ('app.utils', 'app.capped_fetch'):  # both read the clock
            monkeypatch.setattr(f'{module}.time', SimpleNamespace(**{**vars(time), 'monotonic': lambda: now[0]}))
        pulled = []

        def trickle():
            for _ in range(1000):
                pulled.append(1)
                now[0] += 5  # five fake seconds per byte
                yield b' '

        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=trickle())])

        assert verify_object_from_source(announce_activity()) == (None, SIGNED_TOO_BIG)
        assert len(pulled) <= 5

    def test_a_declared_oversize_body_is_refused_without_reading(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'{}', headers={'Content-Length': str(OBJECT_MAX_BYTES + 1)})

        assert verify_object_from_source(announce_activity()) == (None, TOO_BIG)

    def test_a_signed_redirect_is_not_followed(self, app, db_session, http_mock):
        seed_signing_site()
        route = http_mock.get(URI).mock(side_effect=[
            httpx.Response(401), httpx.Response(302, headers={'Location': 'https://elsewhere.example/x'})])

        assert verify_object_from_source(announce_activity()) == (None, 'the signed object fetch returned HTTP 302')
        assert route.call_count == 2

    def test_a_signed_non_200_is_refused_even_with_a_json_body(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(404, json=note_document())])

        assert verify_object_from_source(announce_activity()) == (None, 'the signed object fetch returned HTTP 404')

    def test_a_peer_refusing_both_signature_formats_gets_exactly_two_signed_requests(self, app, db_session,
                                                                                     http_mock):
        seed_signing_site()
        route = http_mock.get(URI).respond(401)

        assert verify_object_from_source(announce_activity()) == (None, 'the signed object fetch returned HTTP 401')
        assert route.call_count == 3
        assert ['signature' in call.request.headers for call in route.calls] == [False, True, True]

    def test_a_deeply_nested_body_refuses_rather_than_raising(self, app, db_session, http_mock):
        """How deep the JSON decoder goes depends on the C stack: with 8 MiB this body raises RecursionError, with 64
        MiB it decodes to a list. It is refused either way.
        """
        http_mock.get(URI).respond(200, content=DEEP)

        assert verify_object_from_source(announce_activity()) in ((None, DEEP_NOT_JSON), (None, NOT_AN_OBJECT))

    def test_a_body_the_decoder_runs_out_of_stack_on_refuses(self, app, db_session, http_mock, monkeypatch):
        """The RecursionError branch on any stack: the decoder is made to raise it for this body."""
        real_loads = json.loads

        def loads(document, *args, **kwargs):
            if (document if isinstance(document, bytes) else document.encode()) == DEEP:
                raise RecursionError('maximum recursion depth exceeded while decoding a JSON array')
            return real_loads(document, *args, **kwargs)

        monkeypatch.setattr(json, 'loads', loads)
        http_mock.get(URI).respond(200, content=DEEP)

        assert verify_object_from_source(announce_activity()) == (None, DEEP_NOT_JSON)

    def test_a_body_that_is_not_utf8_refuses(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'\xff\xfe{}')

        assert verify_object_from_source(announce_activity()) == (None, NOT_JSON.replace('8 bytes', '4 bytes'))
