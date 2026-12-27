"""Relay forwards with no verifiable LD signature: the relay's copy proves nothing about the author, so nothing
in it is stored. The object is fetched from its origin by its id; the copy can only make us skip that fetch.
"""
import uuid

import pytest

from app import db
from app.activitypub import routes
from app.activitypub.signature import LDSignature, VerificationError
from app.models import BannedInstances, utcnow
from app.relays import RELAY_ACCEPTED, RELAY_PENDING
from app.relays import inbound
from tests.factories import a_keypair, make_instance, make_user, signed_inbox_post
from tests.test_relays_inbound import ACTOR, NOTE_URI, make_relay, note

pytestmark = pytest.mark.usefixtures('site', 'redis_double')

AUTHOR = 'https://other.example/users/alice'


@pytest.fixture
def queued(app, monkeypatch):
    """Record what would be fetched; never run the task."""
    monkeypatch.setitem(app.config, 'DEBUG', True)
    calls = []
    monkeypatch.setattr(inbound, 'process_relayed_announce', lambda *args: calls.append(args))
    return calls


@pytest.fixture
def logged(monkeypatch):
    """Record the arguments of inbound's activity log; index 4 is the message."""
    lines = []
    monkeypatch.setattr(inbound, 'log_incoming_ap', lambda *args: lines.append(args))
    return lines


def forward(obj=None, activity_type='Create', actor=AUTHOR):
    return {'id': f'{AUTHOR}/activities/{uuid.uuid4().hex}', 'type': activity_type, 'actor': actor,
            'object': note() if obj is None else obj}


class TestAcceptUnsignedForward:
    """accept_unsigned_forward: what is queued, what is ignored and the reason logged."""

    def test_a_create_is_queued_for_fetch_from_its_origin(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)

        assert inbound.accept_unsigned_forward(relay, forward(), None, 'Create') == ('', 200)

        assert queued == [(relay.id, NOTE_URI)]
        assert logged[-1][4] == 'relayed object queued for fetch from its origin'

    def test_a_bare_string_object_is_queued_without_the_pre_filter(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)

        assert inbound.accept_unsigned_forward(relay, forward(obj=NOTE_URI), None, 'Create') == ('', 200)

        assert queued == [(relay.id, NOTE_URI)]

    def test_a_create_whose_raw_type_is_an_array_is_queued(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward(activity_type=['Create', 'as:Create'])

        assert inbound.accept_unsigned_forward(relay, activity, None, 'Create') == ('', 200)

        assert queued == [(relay.id, NOTE_URI)]

    @pytest.mark.parametrize('activity_type', ['Update', 'Delete', 'Like', 'Announce'])
    def test_any_other_type_is_ignored(self, app, queued, logged, activity_type):
        relay = make_relay(state=RELAY_ACCEPTED)

        assert inbound.accept_unsigned_forward(relay, forward(activity_type=activity_type), None, activity_type) == ('', 200)

        assert queued == []
        assert logged[-1][4] == f'relayed {activity_type} without a verifiable signature'

    @pytest.mark.parametrize('obj', [{'type': 'Note'}, {'id': 7}, 42, ''])
    def test_an_object_without_an_id_is_ignored(self, app, queued, logged, obj):
        relay = make_relay(state=RELAY_ACCEPTED)

        assert inbound.accept_unsigned_forward(relay, forward(obj=obj), None, 'Create') == ('', 200)

        assert queued == []
        assert logged[-1][4] == 'relayed object has no id'

    def test_the_pre_filter_refuses_a_reply_to_a_post_this_instance_lacks(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        obj = note(inReplyTo='https://other.example/notes/unknown')

        assert inbound.accept_unsigned_forward(relay, forward(obj=obj), None, 'Create') == ('', 200)

        assert queued == []
        assert logged[-1][4] == 'relayed reply to a post this instance does not have'

    def test_an_object_on_another_host_than_the_actor_is_never_fetched(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        obj = note(uri='https://elsewhere.example/notes/1')

        assert inbound.accept_unsigned_forward(relay, forward(obj=obj), None, 'Create') == ('', 200)

        assert queued == []
        assert logged[-1][4] == 'relayed object host does not match actor'

    def test_an_object_from_a_banned_instance_is_never_fetched(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        db.session.add(BannedInstances(domain='other.example'))
        db.session.commit()

        assert inbound.accept_unsigned_forward(relay, forward(), None, 'Create') == ('', 200)

        assert queued == []
        assert logged[-1][4] == 'relayed object from a banned instance'

    def test_a_retried_forward_is_queued_once(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward()

        inbound.accept_unsigned_forward(relay, activity, None, activity['type'])
        assert inbound.accept_unsigned_forward(relay, activity, None, activity['type']) == ('', 200)

        assert len(queued) == 1
        assert logged[-1][4] == 'Already aware of this activity'

    def test_a_queueing_failure_releases_the_claim_so_the_retry_is_processed(self, app, logged, monkeypatch):
        monkeypatch.setitem(app.config, 'DEBUG', True)
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward()

        def boom(*args):
            raise RuntimeError('broker down')

        monkeypatch.setattr(inbound, 'process_relayed_announce', boom)
        with pytest.raises(RuntimeError):
            inbound.accept_unsigned_forward(relay, activity, None, activity['type'])
        done = []
        monkeypatch.setattr(inbound, 'process_relayed_announce', lambda *args: done.append(args))

        assert inbound.accept_unsigned_forward(relay, activity, None, activity['type']) == ('', 200)
        assert done == [(relay.id, NOTE_URI)]

    def test_outside_debug_the_task_goes_to_the_background_queue(self, app, logged, monkeypatch):
        monkeypatch.setitem(app.config, 'DEBUG', False)
        relay = make_relay(state=RELAY_ACCEPTED)
        sent = []
        monkeypatch.setattr(inbound.process_relayed_announce, 'apply_async',
                            lambda args, queue: sent.append((args, queue)))

        inbound.accept_unsigned_forward(relay, forward(), None, 'Create')

        assert sent == [((relay.id, NOTE_URI), 'background')]


class TestTheClaimBelongsToTheRelay:
    """The deduplication claim is made for the relay, so the author's own delivery of the activity is still processed,
    and a forward that was refused or failed leaves no claim behind."""

    def test_a_relay_forward_does_not_claim_the_authors_activity_id(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward()

        inbound.accept_unsigned_forward(relay, activity, None, activity['type'])

        assert inbound.claim_activity(activity['id'], AUTHOR) is True

    @pytest.mark.parametrize('kwargs', [{'activity_type': 'Update'},
                                        {'obj': note(uri='https://elsewhere.example/notes/1')}])
    def test_a_refused_forward_holds_no_claim(self, app, queued, logged, kwargs):
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward(**kwargs)

        inbound.accept_unsigned_forward(relay, activity, None, activity['type'])

        assert inbound.claim_activity(activity['id'], relay.actor_id) is True

    def test_a_forward_refused_by_the_ban_gate_holds_no_claim(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        db.session.add(BannedInstances(domain='other.example'))
        db.session.commit()
        activity = forward()

        inbound.accept_unsigned_forward(relay, activity, None, 'Create')

        assert logged[-1][4] == 'relayed object from a banned instance'
        assert inbound.claim_activity(activity['id'], relay.actor_id) is True

    def test_a_failing_pre_filter_strands_no_claim(self, app, queued, logged, monkeypatch):
        relay = make_relay(state=RELAY_ACCEPTED)
        activity = forward()
        working = inbound.relayed_activity_allowed

        def boom(*args):
            raise RuntimeError('db down')

        monkeypatch.setattr(inbound, 'relayed_activity_allowed', boom)
        with pytest.raises(RuntimeError):
            inbound.accept_unsigned_forward(relay, activity, None, activity['type'])
        monkeypatch.setattr(inbound, 'relayed_activity_allowed', working)

        assert inbound.accept_unsigned_forward(relay, activity, None, activity['type']) == ('', 200)
        assert queued == [(relay.id, NOTE_URI)]


class TestHostGate:
    """Only an object on its actor's host is fetched."""

    def test_the_host_comparison_ignores_case(self, app, queued, logged):
        relay = make_relay(state=RELAY_ACCEPTED)
        obj = note(uri='https://OTHER.example/notes/1')

        inbound.accept_unsigned_forward(relay, forward(obj=obj), None, 'Create')

        assert queued == [(relay.id, 'https://OTHER.example/notes/1')]

    @pytest.mark.parametrize('uri, actor', [('https:///notes/1', AUTHOR),
                                            (NOTE_URI, {'id': AUTHOR})])
    def test_an_empty_host_or_a_non_string_actor_is_refused(self, app, queued, logged, uri, actor):
        relay = make_relay(state=RELAY_ACCEPTED)

        inbound.accept_unsigned_forward(relay, forward(obj=uri, actor=actor), None, 'Create')

        assert queued == []
        assert logged[-1][4] == 'relayed object host does not match actor'


@pytest.fixture
def author(app, monkeypatch):
    """A remote author with a key pair. DEBUG lets the test sign for a .local host."""
    monkeypatch.setitem(app.config, 'DEBUG', True)
    instance = make_instance('other.example')
    alice = make_user(instance, 'alice', with_keys=True)
    alice.ap_fetched_at = utcnow()
    db.session.commit()
    return alice


def deliver(app, author, relay_private_key, monkeypatch, ld=None, activity_type='Create'):
    """POST an activity by `author` to /inbox, HTTP-signed by the relay. `ld`: None = no LD signature; else the body
    carries one and LDSignature.verify_signature does `ld` (True or an exception)."""
    processed = []
    monkeypatch.setattr(routes, 'process_inbox_request', lambda *a, **k: processed.append((a, k)))
    activity = {'id': f'{author.ap_profile_id}/a/{uuid.uuid4().hex}', 'type': activity_type,
                'actor': author.ap_profile_id, 'object': note(attributedTo=author.ap_profile_id,
                                                              uri=f'{author.ap_profile_id}/notes/1')}
    if ld is not None:
        activity['signature'] = {'type': 'RsaSignature2017'}

        def verify(*args, **kwargs):
            if ld is True:
                return True
            raise ld
        monkeypatch.setattr(LDSignature, 'verify_signature', verify)
    signer = type('Sender', (), {'private_key': relay_private_key, 'ap_profile_id': ACTOR})()
    with app.test_client() as client:
        return signed_inbox_post(client, activity, signer), processed, activity


class TestSharedInboxUnsignedForward:
    """The same through POST /inbox: only an accepted relay's verified signature turns the 400 into a fetch."""

    def test_an_accepted_relays_forward_with_no_ld_signature_is_queued_not_refused(self, app, author, queued,
                                                                                    monkeypatch):
        keys = a_keypair()
        relay = make_relay(state=RELAY_ACCEPTED, public_key=keys[1])

        response, processed, activity = deliver(app, author, keys[0], monkeypatch)

        assert response.status_code == 200
        assert queued == [(relay.id, activity['object']['id'])]
        assert processed == []   # nothing is created from the relay's copy

    def test_an_array_typed_create_with_no_ld_signature_is_queued(self, app, author, queued, monkeypatch):
        keys = a_keypair()
        relay = make_relay(state=RELAY_ACCEPTED, public_key=keys[1])

        response, processed, activity = deliver(app, author, keys[0], monkeypatch, activity_type=['Create'])

        assert response.status_code == 200
        assert queued == [(relay.id, activity['object']['id'])]
        assert processed == []

    def test_an_ld_signature_that_does_not_verify_is_queued_too(self, app, author, queued, monkeypatch):
        keys = a_keypair()
        relay = make_relay(state=RELAY_ACCEPTED, public_key=keys[1])

        response, processed, activity = deliver(app, author, keys[0], monkeypatch,
                                                ld=VerificationError('does not cover the document'))

        assert response.status_code == 200
        assert queued == [(relay.id, activity['object']['id'])]
        assert processed == []

    def test_an_ld_signed_forward_keeps_its_path(self, app, author, queued, monkeypatch):
        keys = a_keypair()
        relay = make_relay(state=RELAY_ACCEPTED, public_key=keys[1])

        response, processed, _activity = deliver(app, author, keys[0], monkeypatch, ld=True)

        assert response.status_code == 200
        assert queued == []
        assert len(processed) == 1 and processed[0][1] == {'relay_id': relay.id, 'ld_signed': True}

    @pytest.mark.parametrize('ld', [None, VerificationError('bad')])
    def test_a_pending_relay_still_gets_400(self, app, author, queued, monkeypatch, ld):
        keys = a_keypair()
        make_relay(state=RELAY_PENDING, public_key=keys[1])

        response, processed, _activity = deliver(app, author, keys[0], monkeypatch, ld=ld)

        assert response.status_code == 400
        assert queued == [] and processed == []

    @pytest.mark.parametrize('ld', [None, VerificationError('bad')])
    def test_a_key_that_is_no_relays_still_gets_400(self, app, author, queued, monkeypatch, ld):
        keys = a_keypair()
        other = next(pair[1] for pair in (a_keypair() for _ in range(10)) if pair[1] != keys[1])
        make_relay(state=RELAY_ACCEPTED, public_key=other)

        response, processed, _activity = deliver(app, author, keys[0], monkeypatch, ld=ld)

        assert response.status_code == 400
        assert queued == [] and processed == []

    def test_a_relay_signature_refused_for_an_unsigned_required_header_still_gets_400(self, app, author, queued,
                                                                                       monkeypatch):
        keys = a_keypair()
        make_relay(state=RELAY_ACCEPTED, public_key=keys[1])

        def refuse(*args, **kwargs):
            raise VerificationError('unsigned required header: digest')
        monkeypatch.setattr(inbound.HttpSignature, 'verify_request', refuse)

        response, processed, _activity = deliver(app, author, keys[0], monkeypatch)

        assert response.status_code == 400
        assert queued == [] and processed == []
