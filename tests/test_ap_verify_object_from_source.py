"""verify_object_from_source (app/activitypub/util.py) is the impersonation
defence for Announce-wrapped objects. A peer sends an activity naming an
`object` URI; the function decides whether to believe that object really
belongs to the peer named in `actor`, and on success REPLACES
request_json['object'] with the document it fetched.

IT RETURNS A PAIR: `(request_json, None)` on success, `(None, reason)` on
every refusal. The reason is a short string naming which check refused, and
it exists because there are ten distinct refusal paths and the single caller
(app/activitypub/routes.py) used to log the same sentence for all of them --
an operator reading the incoming-activity log could not tell a malformed URI
from an impersonation attempt from a peer that was simply unreachable. Every
refusal test below therefore asserts WHICH reason came back, not merely that
something was refused; a reason no test observes is a refusal path no test
covers.

TWO SEPARATE GUARDS, not one. The function compares hosts twice, around
the fetch:

  guard 1 (pre-fetch)  the object URI's host vs the actor's host
  guard 2 (post-fetch) the object URI's host vs the fetched document's
                       attributedTo host

A test that fails guard 1 returns before the fetch and so never reaches
guard 2, which means one "mismatched host" test cannot prove both work.
Each guard gets its own refusal case AND its own acceptance case below, in
TestPreFetchHostComparison and TestPostFetchHostComparison
respectively; TestSuccessfulVerification is the shared acceptance case that
both guards must pass through. The two guards now also return DIFFERENT
reasons, which is what lets a test say which of them refused.

PROVING THE PRE-FETCH REFUSALS DO NOT FETCH. The guard-1 refusal tests do
not request the `http_mock` fixture at all, and register no route anywhere.
The session-scoped autouse `block_outbound_http` router (tests/conftest.py)
is still active, and it registers zero routes, so any outbound httpx
request raises respx's AllMockedAssertionError. That error is neither
httpx.HTTPError nor any of the exception types app.utils.get_request_capped
normalises (httpx.InvalidURL, ValueError, httpx.StreamError), so it is
caught by nothing in verify_object_from_source -- its JSON `except` wraps
the parse of the body, not the network call -- so it propagates and the
test ERRORS. "No fetch happened" is therefore proved by
the absence of a route plus a passing test, not by interrogating a mock.

HOSTS RATHER THAN AUTHORITIES. Both guards go through `host_of`, which
reads `urlparse(...).hostname`: userinfo and port stripped, the remainder
lowercased. The authority string they used to compare instead
(`urlparse(...).netloc`) carries both, and the port is where that bit: a
peer inconsistent about the port between `actor`, `object` and
`attributedTo` names the same host every time and was falsely REFUSED, which
in this function means the announced content was dropped rather than merely
one activity declined. TestHostRatherThanAuthority is where that acceptance
is now pinned, at each guard separately. Userinfo never was a hole in the
other direction -- `hostname` is a pure function of `netloc`'s own string,
so two EQUAL authorities can never yield different hosts -- and the test
that records this keeps refusing under either reading.

THE EMPTY HOST. `host_of` returns '' for a URL with no host and for one
urlparse refuses outright, and '' == '' is true, so an empty host must never
be allowed to satisfy a comparison. It cannot here: the `not uri_domain`
guard returns before either comparison runs, so the object URI's host is
non-empty at both of them and an empty host on the other side can only ever
compare unequal. That is a claim about behaviour, so it is tested at both
guards -- see the two "will not parse" tests. Under the previous authority
comparison those two inputs raised ValueError out of the function instead.

TIMING. R-NORETRY: verify_object_from_source fetches once and never sleeps
(get_request_capped, which never retries; the signed fetch is signed_get_capped). The
transport-failure tests patch both sleep bindings with a Mock and assert it
was never called and that the respx route saw exactly the expected requests.

THE Site ROW. Nothing seeds one automatically: `db_session` truncates, and a
Site row exists in a test only if that test calls make_site()
(tests/factories.py) itself. Two consequences pull in opposite directions
and are both deliberate here.

The 401 branch reads Site.query.get(1).private_key, so a test that reaches
it must create the row -- and make_site()'s row carries private_key=None,
which fails as a PEM key before any network call. Hence
`seed_signing_site` (tests/factories.py), which calls make_site() AND
assigns a real keypair. tests/test_ap_remote_object_to_json.py covers the
identical fetch-and-retry structure in a sibling function and needs exactly
the same row, which is why that helper is shared rather than restated here.

test_a_404_refuses goes the other way and calls neither, so no Site row
exists in it at all. That is the point: a `status_code == 401` mutation
misrouting its 404 into the signed branch refuses with the no-Site-row
reason (D6) instead of passing quietly. "No Site row exists" and "the Site row carries
private_key=None" are statements about different tests, not a contradiction.

THE TWO JSON PARSES. The `.json()` calls in the 200 branch and the 401
branch each have their own `except JSONDecodeError`. Both copies are
covered separately below, because a duplicated construct with only one copy
tested lets a mutation on the untested copy survive silently -- and because
the two now return different reasons, each test can say which copy ran.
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

# A URL urlparse refuses: an opening IPv6 bracket with no closing one makes
# urlsplit raise ValueError, which host_of turns into ''.
UNPARSEABLE = 'https://[oops/u/mallory'

NO_HOST = 'the object URI has no host'
ACTOR_MISMATCH = 'the announcing actor is on a different host than the object URI'
FETCH_FAILED = 'the object could not be fetched'
NOT_JSON = f'the object response was not JSON: {URI} answered with 8 bytes of something else'
NOT_AN_OBJECT = 'the fetched object is not a JSON object'
# Nested deeper than the JSON decoder goes on an 8 MiB C stack (see test_a_deeply_nested_body_refuses_rather_than_raising).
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

# Both sleep call sites reachable from this function are neutralised by the
# shared no_real_sleeping fixture -- see the module docstring's TIMING
# paragraph for why both are needed.
pytestmark = pytest.mark.usefixtures('no_real_sleeping')


class TestSuccessfulVerification:
    """The acceptance case both guards must let through. This is guard 1's
    presence case AND guard 2's presence case: inverting either comparison
    fails this test.
    """

    def test_a_same_host_object_attributed_to_that_host_replaces_the_object(self, app, db_session, http_mock):
        """Production change that fails this: inverting either `!=` to `==`,
        dropping the `request_json['object'] = object` assignment, or
        returning a reason alongside a successful object."""
        http_mock.get(URI).respond(200, json=note_document())
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert result['object'] == note_document()
        assert result['actor'] == ACTOR


class TestPreFetchHostComparison:
    """Guard 1, which runs BEFORE the fetch. No test here requests
    `http_mock` or registers any route, so a fetch would raise out of
    get_request_capped and error the test -- see the module docstring's PROVING THE
    PRE-FETCH REFUSALS DO NOT FETCH paragraph.
    """

    def test_an_object_uri_with_no_host_refuses_without_fetching(self, app, db_session):
        """`host_of('objects/1')` is '', which the `if not uri_domain` guard
        refuses outright. Production change that fails this: deleting that
        guard (the function would then fetch a schemeless URI) or inverting
        it to `if uri_domain`."""
        request_json = announce_activity(object_uri='objects/1')

        assert verify_object_from_source(request_json) == (None, NO_HOST)
        assert request_json['object'] == 'objects/1'

    def test_an_object_uri_that_will_not_parse_refuses_without_fetching(self, app, db_session):
        """host_of degrades urlparse's ValueError to '', so an object URI
        urlparse refuses reaches the same guard as one with no host at all,
        rather than raising out of the function as it did when the guard read
        `netloc` directly."""
        request_json = announce_activity(object_uri=UNPARSEABLE)

        assert verify_object_from_source(request_json) == (None, NO_HOST)
        assert request_json['object'] == UNPARSEABLE

    def test_an_actor_on_a_different_host_refuses_without_fetching(self, app, db_session):
        """Production change that fails this: deleting `if create_domain !=
        uri_domain`, or weakening it to compare something both sides share.
        The presence half of this pair is TestSuccessfulVerification, which
        the inverted (`==`) mutation fails."""
        request_json = announce_activity(actor=f'https://{OTHER_HOST}/u/mallory')

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)
        assert request_json['object'] == URI

    def test_an_actor_that_will_not_parse_refuses_without_fetching(self, app, db_session):
        """The empty-host obligation at guard 1: host_of returns '' for an
        actor urlparse refuses, and '' must not be allowed to satisfy the
        comparison. It cannot, because the guard above has already proved the
        object URI's host non-empty. This test pins the refusal and that the
        ValueError is absorbed rather than propagated; it does not pin the
        ordering, because its own object URI parses, so removing the earlier
        guard leaves this case refusing for the same reason it does now. The
        test that pins the ordering is
        test_an_object_uri_that_will_not_parse_refuses_without_fetching,
        whose NO_HOST reason becomes ACTOR_MISMATCH if that guard goes."""
        request_json = announce_activity(actor=UNPARSEABLE)

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)
        assert request_json['object'] == URI


class TestPostFetchHostComparison:
    """Guard 2, which runs AFTER the fetch and compares the object URI's
    host against the fetched document's attributedTo. Reaching it at all
    requires guard 1 to pass, which is why these tests keep actor and
    object on the same host and vary only the FETCHED document.
    """

    def test_a_document_attributed_to_a_different_host_refuses(self, app, db_session, http_mock):
        """The impersonation case this guard exists for: the peer names an
        object URI on its own host, but the document that URI actually
        serves claims to belong to someone else. Production change that
        fails this: deleting `if uri_domain != actor_domain`. Its presence
        half is TestSuccessfulVerification, which the inverted (`==`)
        mutation fails."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=f'https://{OTHER_HOST}/u/mallory'))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)
        assert request_json['object'] == URI

    def test_a_document_with_an_empty_attributed_to_string_refuses(self, app, db_session, http_mock):
        """`host_of('')` is '', which cannot equal a real uri_domain.
        Distinct from the case above because it exercises the comparison
        against '' rather than against a rival host."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=''))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_document_whose_attributed_to_will_not_parse_refuses(self, app, db_session, http_mock):
        """The empty-host obligation at guard 2, and the mirror of
        test_an_actor_that_will_not_parse_refuses_without_fetching: host_of
        absorbs urlparse's ValueError into '', which the comparison must
        refuse rather than let match another ''."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=UNPARSEABLE))
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, ATTRIBUTED_ELSEWHERE)


class TestRequiredKeys:
    """`if not 'id' in object or not 'type' in object or not 'attributedTo'
    in object` -- three operands, one test each, so dropping any single
    operand is caught. All three share one reason, because an operator's
    next step is the same whichever key is missing.
    """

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
    """The four shapes attributedTo is destructured into before guard 2
    compares it: a string, a dict carrying 'id', a list (first string, or
    first dict whose type is 'Person'), and anything else -- which falls to
    the chain's `else`, the only refusal here that is not guard 2's.
    """

    def test_a_dict_with_an_id_matches_on_that_ids_host(self, app, db_session, http_mock):
        """Production change that fails this: dropping the `isinstance(...,
        dict) and 'id' in ...` branch, which would send this input to the
        `else`."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to={'type': 'Person', 'id': ACTOR}))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_dict_with_an_id_on_another_host_refuses(self, app, db_session, http_mock):
        """The dict branch's refusal half: the branch must read the host out
        of 'id', not merely accept any dict. The reason proves it reached
        guard 2 rather than the shape chain's `else`."""
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to={'type': 'Person', 'id': f'https://{OTHER_HOST}/u/mallory'}))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_dict_without_an_id_refuses_as_an_unusable_shape(self, app, db_session, http_mock):
        """No 'id' key means the dict branch's second operand is False, so
        the chain falls through the list branch to the `else` -- which the
        reason distinguishes from a guard-2 refusal. Production change that
        fails this: dropping the `'id' in ...` operand, which would then
        raise KeyError rather than refuse."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to={'type': 'Person', 'name': 'alice'}))

        assert verify_object_from_source(announce_activity()) == (None, UNUSABLE_ATTRIBUTED_TO)

    def test_a_list_matches_on_the_first_string(self, app, db_session, http_mock):
        """The loop breaks on the first string, so a later entry on a rival
        host is never consulted. Production change that fails this:
        removing the `break` after the string branch, which would let the
        last entry win instead of the first."""
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to=[ACTOR, f'https://{OTHER_HOST}/u/mallory']))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_list_whose_first_string_is_on_another_host_refuses(self, app, db_session, http_mock):
        """The mirror of the test above, and the reason it is worth having
        both: first-wins is only proved by showing that a matching entry
        LATER in the list does not rescue a mismatching first one."""
        http_mock.get(URI).respond(
            200, json=note_document(attributed_to=[f'https://{OTHER_HOST}/u/mallory', ACTOR]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_a_list_matches_on_the_first_person_dicts_id(self, app, db_session, http_mock):
        """A non-Person dict matches neither loop branch, so iteration
        continues past it to the Person dict. Production change that fails
        this: dropping the `a.get('type') == 'Person'` test, which would
        take the Group's id (a rival host) instead."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[
            {'type': 'Group', 'id': f'https://{OTHER_HOST}/c/news'},
            {'type': 'Person', 'id': ACTOR},
        ]))
        request_json = announce_activity()

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None

    def test_a_person_dict_whose_id_is_not_a_string_refuses(self, app, db_session, http_mock):
        """The loop breaks on the first Person dict whether or not its 'id'
        is usable, leaving actor_domain at '' -- so a Person entry with a
        non-string id refuses at guard 2, and does NOT fall through to the
        usable entry behind it."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[
            {'type': 'Person', 'id': 12345},
            ACTOR,
        ]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_an_empty_list_refuses(self, app, db_session, http_mock):
        """The loop body never runs, so actor_domain stays '' and guard 2
        refuses. Production change that fails this: initialising
        actor_domain to uri_domain rather than ''."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=[]))

        assert verify_object_from_source(announce_activity()) == (None, ATTRIBUTED_ELSEWHERE)

    def test_an_integer_attributed_to_refuses_as_an_unusable_shape(self, app, db_session, http_mock):
        """The fourth shape -- anything that is not a str, an id-carrying
        dict, or a list reaches the if/elif chain's `else`. The reason is
        what separates it from the shapes above that produce '' and refuse
        at guard 2 instead; deleting the `else` would let this input reach
        guard 2 and come back with the other reason."""
        http_mock.get(URI).respond(200, json=note_document(attributed_to=12345))

        assert verify_object_from_source(announce_activity()) == (None, UNUSABLE_ATTRIBUTED_TO)


class TestHostRatherThanAuthority:
    """Both guards compare `host_of(...)`, which is `urlparse(...).hostname`,
    rather than the authority string `urlparse(...).netloc` they compared
    before. The authority carries userinfo and a port; neither identifies the
    host.

    The port is where that bit. https://remote.example:8443/x and
    https://remote.example/x are the same host but different authority
    STRINGS, so a peer INCONSISTENT about the port between `actor`, `object`
    and `attributedTo` was falsely REFUSED -- and because this function gates
    whether a fetched object is believed at all, the refusal dropped the
    announced content rather than merely declining one activity. Both guards
    had the defect independently, so both acceptances are pinned.

    Userinfo never ran the other way: `hostname` is a pure function of
    `netloc`'s own string, so two EQUAL authorities can never yield different
    hosts, and controlling both strings still cannot make two different real
    hosts compare equal. The last test records that, and refuses under either
    reading.
    """

    def test_a_port_only_on_the_object_uri_is_accepted(self, app, db_session, http_mock):
        """actor host 'remote.example', object authority
        'remote.example:8443' -- the same host, and now accepted. Under the
        authority comparison this refused before any fetch, which is why it
        needed no route; it needs one now, and that route being HIT is the
        behaviour change."""
        uri = f'https://{HOST}:8443/objects/1'
        http_mock.get(uri).respond(200, json=note_document(uri=uri))
        request_json = announce_activity(object_uri=uri)

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert request_json['object'] == note_document(uri=uri)

    def test_a_port_absent_only_from_attributed_to_is_accepted(self, app, db_session, http_mock):
        """The same fix at guard 2, which needs its own case because guard 1
        returns before guard 2 is reached. actor and object agree on
        authority 'remote.example:8443'; the document is attributed to the
        same host without the port, so the authority comparison refused and
        the host comparison accepts."""
        uri = f'https://{HOST}:8443/objects/1'
        http_mock.get(uri).respond(200, json=note_document(attributed_to=ACTOR, uri=uri))
        request_json = announce_activity(object_uri=uri, actor=f'https://{HOST}:8443/u/alice')

        result, reason = verify_object_from_source(request_json)

        assert result is request_json
        assert reason is None
        assert request_json['object'] == note_document(attributed_to=ACTOR, uri=uri)

    def test_userinfo_naming_the_peer_does_not_make_a_rival_host_pass(self, app, db_session):
        """`https://remote.example@attacker.example/objects/1` has authority
        'remote.example@attacker.example' and host 'attacker.example'. Both
        readings refuse it against actor host 'remote.example' -- recorded to
        show that the userinfo form, which LOOKS like an impersonation
        vector, is not one, and that reading the host rather than the
        authority did not open one."""
        request_json = announce_activity(object_uri=f'https://{HOST}@{OTHER_HOST}/objects/1')

        assert verify_object_from_source(request_json) == (None, ACTOR_MISMATCH)


class TestFetchOutcomes:
    """The fetch itself, between the two guards. Every one of these is a
    refusal, so each also confirms request_json['object'] is left as the
    bare URI -- an unfetched object is never treated as verified -- and each
    names a different reason, which is what tells an operator whether the
    peer was unreachable, answered with something that was not JSON, or
    answered with a status this function does not handle.
    """

    def test_an_unparseable_200_body_refuses(self, app, db_session, http_mock):
        """The 200 branch's `except JSONDecodeError` around `.json()`.
        Production change that fails this: removing that handler, which
        would raise instead of refusing, or narrowing it to an exception
        httpx's json() does not raise."""
        http_mock.get(URI).respond(200, content=b'not json', headers={'content-type': 'application/json'})
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, NOT_JSON)
        assert request_json['object'] == URI

    def test_a_404_refuses_and_names_the_status(self, app, db_session, http_mock):
        """No Site row exists in this test, so a `status_code == 401`
        mutation that routed this response into the signed branch would
        refuse with the no-Site-row reason rather than this one. The
        status is carried in the reason because it is the one thing an
        operator needs and the response itself is not kept."""
        http_mock.get(URI).respond(404, json=note_document())

        assert verify_object_from_source(announce_activity()) == (None, 'the object fetch returned HTTP 404')

    def test_a_401_retries_with_a_signed_request_and_uses_its_body(self, app, db_session, http_mock):
        """respx matches by (method, url), so both fetches share one route
        with an ordered side_effect list: the first entry answers the unsigned
        get_request_capped, the second the signed retry. The signed body carries a
        marker absent from anything else, so the returned object proves the
        SIGNED response is what was used."""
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
        """The 401 branch's OWN `except JSONDecodeError` around `.json()` --
        a second copy of the construct covered by
        test_an_unparseable_200_body_refuses, tested separately so a mutation
        on either copy is caught. The two reasons differ, so this test also
        proves which copy ran."""
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.Response(200, content=b'not json', headers={'content-type': 'application/json'}),
        ])

        assert verify_object_from_source(announce_activity()) == (None, SIGNED_NOT_JSON)

    def test_a_401_with_no_site_row_refuses(self, app, db_session, http_mock):
        """D6, fixed: with no Site row there is no key to sign the retry
        with, so the 401 branch refuses like every other failure path rather
        than raising AttributeError on None.private_key."""
        http_mock.get(URI).respond(401)
        request_json = announce_activity()

        assert verify_object_from_source(request_json) == (None, NO_SIGNING_SITE)
        assert request_json['object'] == URI

    def test_a_signed_fetch_failure_refuses_without_a_retry(self, app, db_session, http_mock, monkeypatch):
        """R-NORETRY: inbox processing never retries. One 401, one failed
        signed fetch: exactly two requests, no sleep, refused."""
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
        """R-NORETRY: get_request_capped never retries, and nor does the caller.
        Production change that fails this: any second attempt or sleep."""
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
        """httpx.ReadError once took its own retry clause in get_request."""
        sleeps = Mock()
        monkeypatch.setattr('time.sleep', sleeps)
        monkeypatch.setattr('app.utils.sleep', sleeps)
        route = http_mock.get(URI).mock(side_effect=[httpx.ReadError('boom'), httpx.Response(200, json=note_document())])

        assert verify_object_from_source(announce_activity()) == (None, FETCH_FAILED)
        assert route.call_count == 1
        sleeps.assert_not_called()

    @pytest.mark.parametrize('error', [httpx.InvalidURL('bad url'), ValueError('bad value'), httpx.StreamError('stream')])
    def test_a_non_http_error_from_the_client_is_normalised_and_refused(self, app, db_session, monkeypatch, error):
        """get_request_capped maps InvalidURL, ValueError and StreamError (none an
        HTTPError) to httpx.HTTPError, so the caller refuses instead of raising."""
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
    """Both fetches go through get_request_capped: a hostile origin's huge or slow body is cut off, not buffered,
    and the signed retry (signed_get_capped) is no exception -- it was the uncapped path."""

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
        for module in ('app.utils', 'app.capped_fetch'):   # both read the clock
            monkeypatch.setattr(f'{module}.time', SimpleNamespace(**{**vars(time), 'monotonic': lambda: now[0]}))
        pulled = []

        def trickle():
            for _ in range(1000):
                pulled.append(1)
                now[0] += 5   # five fake seconds per byte
                yield b' '

        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=trickle())])

        assert verify_object_from_source(announce_activity()) == (None, SIGNED_TOO_BIG)
        assert len(pulled) <= 5

    def test_a_declared_oversize_body_is_refused_without_reading(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'{}', headers={'Content-Length': str(OBJECT_MAX_BYTES + 1)})

        assert verify_object_from_source(announce_activity()) == (None, TOO_BIG)

    def test_a_signed_redirect_is_not_followed(self, app, db_session, http_mock):
        """No route serves the Location, so following it would error the test."""
        seed_signing_site()
        route = http_mock.get(URI).mock(side_effect=[
            httpx.Response(401), httpx.Response(302, headers={'Location': 'https://elsewhere.example/x'})])

        assert verify_object_from_source(announce_activity()) == (None, 'the signed object fetch returned HTTP 302')
        assert route.call_count == 2

    def test_a_signed_non_200_is_refused_even_with_a_json_body(self, app, db_session, http_mock):
        """The signed body used to be parsed whatever the status, so a 404 carrying a Note was accepted."""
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
        """How deep the JSON decoder goes depends on the C stack, not on sys.getrecursionlimit() (Python 3.14 guards C
        recursion by the stack it has left): with an 8 MiB stack this body raises RecursionError, with 64 MiB or an
        unlimited one it decodes to a list. It is refused either way, and never raises."""
        http_mock.get(URI).respond(200, content=DEEP)

        assert verify_object_from_source(announce_activity()) in ((None, DEEP_NOT_JSON), (None, NOT_AN_OBJECT))

    def test_a_body_the_decoder_runs_out_of_stack_on_refuses(self, app, db_session, http_mock, monkeypatch):
        """The RecursionError branch whatever the stack: the decoder runs out of it on this body."""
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
