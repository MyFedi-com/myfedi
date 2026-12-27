"""app/activitypub/signature.py: checking a signed request (date, digest, signature), signing one, the post_request
delivery task with its retries and refusals, and JSON-LD signatures.
The errors raised for bad input are asserted by type: the inbox handles VerificationFormatError and VerificationError,
and any other exception would be a 500 that any host could cause.
"""
import base64

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from app import db
from app.constants import AP_FETCH_ACCEPT
from app.activitypub.signature import (HttpSignature, VerificationFormatError, parse_signature_header,
                                       signature_part)
from app.models import SendQueue, utcnow
from app.capped_fetch import RequestNotSendable

pytestmark = pytest.mark.usefixtures('site')


def _verifies_as(sent, public_key, request_target_line):
    """True when the cavage signature on the request `sent` (an httpx.Request) verifies, by an independent rebuild
    of its signing string, with `request_target_line` as the (request-target) line and every other listed header
    read off the request as sent. Raises InvalidSignature otherwise."""
    names = parse_signature_header(sent.headers['Signature'])['headers'].split()
    lines = [request_target_line if name == '(request-target)' else f'{name}: {sent.headers[name]}' for name in names]
    key = serialization.load_pem_public_key(public_key.encode('ascii'))
    key.verify(base64.b64decode(parse_signature_header(sent.headers['Signature'])['signature']),
               '\n'.join(lines).encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
    return True


def _inbox_request(app, headers=None, body=b'{"type": "Create"}', with_digest=True):
    """A request shaped like the one the inbox hands precheck. The digest is computed from the body, because precheck
    compares them."""
    sent = {'Content-Type': 'application/activity+json'}
    if with_digest:
        sent['Digest'] = HttpSignature.calculate_digest(body)
    sent.update(headers or {})
    return app.test_request_context('/inbox', method='POST', data=body, headers=sent)


@pytest.mark.parametrize('date_header, why', [
    ('not a date', 'unparseable'),
    ('', 'empty'),
    ('Tue, 16 Sep 2026 12:00:00', 'well formed but carrying no timezone'),
])
def test_a_bad_date_header_is_a_format_error_not_a_crash(app, date_header, why):
    """The last has no timezone, which subtracting it from an aware time would turn into a TypeError."""
    from flask import request
    with _inbox_request(app, {'Date': date_header}):
        with pytest.raises(VerificationFormatError):
            HttpSignature.precheck(request)


def test_a_naive_date_within_the_hour_is_accepted_as_utc(app):
    """An IMF-fixdate with its zone cut off is none of the forms RFC 9110 section 5.6.7 lists; reading it as UTC is
    harmless leniency."""
    from datetime import datetime, timezone
    from email.utils import format_datetime
    from flask import request
    naive_now = format_datetime(datetime.now(timezone.utc)).replace(' +0000', '').replace(' GMT', '')

    with _inbox_request(app, {'Date': naive_now}):
        HttpSignature.precheck(request)


def test_a_date_an_hour_and_a_half_old_is_still_refused(app):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from flask import request
    stale = format_datetime(datetime.now(timezone.utc) - timedelta(minutes=90))

    with _inbox_request(app, {'Date': stale}):
        with pytest.raises(VerificationFormatError, match='Date is too far away'):
            HttpSignature.precheck(request)


def test_a_current_date_with_a_timezone_passes(app):
    from datetime import datetime, timezone
    from email.utils import format_datetime
    from flask import request

    with _inbox_request(app, {'Date': format_datetime(datetime.now(timezone.utc))}):
        HttpSignature.precheck(request)


def test_a_missing_date_header_is_a_format_error(app):
    from flask import request

    with _inbox_request(app):
        with pytest.raises(VerificationFormatError, match='No date header present'):
            HttpSignature.precheck(request)


def test_a_missing_digest_header_is_a_format_error(app):
    from flask import request

    with _inbox_request(app, with_digest=False):
        with pytest.raises(VerificationFormatError, match='No digest header present'):
            HttpSignature.precheck(request)


def test_a_digest_that_does_not_match_the_body_is_a_format_error(app):
    """The digest of a different body, as a replayed or edited request would have."""
    from flask import request
    other = HttpSignature.calculate_digest(b'{"type": "Delete"}')

    with _inbox_request(app, {'Digest': other}):
        with pytest.raises(VerificationFormatError, match='Digest is incorrect'):
            HttpSignature.precheck(request)


NOW = 1_800_000_000   # a fixed clock: 2027-01-15 08:00:00 UTC


@pytest.mark.parametrize('form, date_header', [
    ('IMF-fixdate', 'Fri, 15 Jan 2027 08:00:00 GMT'),
    ('rfc850', 'Friday, 15-Jan-27 08:00:00 GMT'),
    ('asctime', 'Fri Jan 15 08:00:00 2027'),
])
def test_each_http_date_form_recipients_must_accept_is_read(app, form, date_header):
    """RFC 9110 section 5.6.7: a recipient MUST accept all three HTTP-date forms. The clock is injected, so a
    date exactly at it is fresh and the same date read an hour and a minute later is not."""
    from flask import request

    with _inbox_request(app, {'Date': date_header}):
        HttpSignature.precheck(request, now=NOW)
        with pytest.raises(VerificationFormatError, match='Date is too far away'):
            HttpSignature.precheck(request, now=NOW + 3660)


def _digest(algorithm, body, name=None):
    import hashlib
    return f"{name or algorithm}={base64.b64encode(hashlib.new(algorithm, body).digest()).decode('ascii')}"


BODY = b'{"type": "Create"}'


@pytest.mark.parametrize('digest', [
    _digest('sha256', BODY, 'SHA-256'),
    _digest('sha256', BODY, 'sha-256'),
    _digest('sha256', BODY, 'Sha-256'),
    _digest('sha512', BODY, 'SHA-512'),
    f"{_digest('sha256', BODY, 'SHA-256')},{_digest('sha512', BODY, 'SHA-512')}",
    f"{_digest('sha256', BODY, 'SHA-256')}, {_digest('sha512', BODY, 'sha-512')}",
    f"MD5=nope, {_digest('sha256', BODY, 'SHA-256')}",
], ids=['upper', 'lower', 'mixed case', 'sha-512', 'list', 'list with space', 'unknown algorithm beside'])
def test_a_digest_is_read_as_rfc_3230_writes_it(app, digest):
    """RFC 3230: digest-algorithm tokens are case-insensitive (section 4.1.1) and the header may carry a comma-separated
    list of instance-digests (section 4.3.2); an algorithm not known here is ignored."""
    from flask import request

    with _inbox_request(app, {'Digest': digest, 'Date': 'Fri, 15 Jan 2027 08:00:00 GMT'}, body=BODY,
                        with_digest=False):
        HttpSignature.precheck(request, now=NOW)


@pytest.mark.parametrize('digest, error', [
    (f"{_digest('sha256', BODY, 'SHA-256')},{_digest('sha512', b'other', 'SHA-512')}", 'Digest is incorrect'),
    (_digest('sha512', b'other', 'sha-512'), 'Digest is incorrect'),
    ('SHA-256=not base64!', 'Digest is incorrect'),
    ('MD5=abc', 'Digest has no supported algorithm'),
    ('nonsense', 'Digest has no supported algorithm'),
])
def test_a_digest_any_supported_part_of_which_is_wrong_is_refused(app, digest, error):
    """Every supported instance-digest must match, so a correct SHA-256 beside a wrong SHA-512 is refused; a
    header naming no algorithm known here checks nothing and is refused too, as Content-Digest's is."""
    from flask import request

    with _inbox_request(app, {'Digest': digest, 'Date': 'Fri, 15 Jan 2027 08:00:00 GMT'}, body=BODY,
                        with_digest=False):
        with pytest.raises(VerificationFormatError, match=error):
            HttpSignature.precheck(request, now=NOW)


def test_a_value_keeps_everything_after_its_first_equals(app):
    """A base64 value ends in '=' padding."""
    header = 'keyId="https://remote.example/u/bob#main-key",signature="YWJj=="'

    assert signature_part(header, 'signature') == 'YWJj=='


def test_a_part_with_no_equals_is_skipped(app):
    """The header is the peer's, so a stray comma must not raise. The key that is present is still found after the part
    that is skipped."""
    assert signature_part('created,created=1758240000', 'created') == '1758240000'
    assert signature_part('nonsense', 'created') == ''


def test_an_absent_signature_header_gives_the_not_found_answer(app):
    assert signature_part(None, 'created') == ''
    assert signature_part('', 'created') == ''


def test_a_key_that_is_not_present_gives_an_empty_string(app):
    header = 'keyId="https://remote.example/u/bob#main-key",algorithm="rsa-sha256"'

    assert signature_part(header, 'created') == ''


def test_whitespace_around_the_key_and_the_value_is_stripped(app):
    assert signature_part('algorithm="hs2019", created = 1758240000 ', 'created') == '1758240000'


class _Response:
    """The parts of an httpx response post_request reads. `closed` records whether the task closed it."""

    def __init__(self, status_code=200, text='', payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload or {}
        self.closed = False

    def json(self):
        return self._payload

    def close(self):
        self.closed = True


def _deliver(response=None, raises=None, **kwargs):
    """Run the task with HttpSignature.signed_request doubled."""
    from unittest.mock import patch
    from app.activitypub.signature import post_request
    body = kwargs.pop('body', {'type': 'Create', 'id': 'https://local.example/activities/1'})
    call = dict(uri='https://remote.example/inbox', body=body, private_key='a-key',
                key_id='https://local.example/u/alice#main-key')
    call.update(kwargs)
    with patch('app.activitypub.signature.HttpSignature.signed_request') as signed:
        if raises is not None:
            signed.side_effect = raises
        else:
            signed.return_value = response if response is not None else _Response()
        post_request(**call)
    return signed


def _log():
    from app.models import ActivityPubLog
    return ActivityPubLog.query.one()


def test_a_delivered_activity_is_logged_as_a_success(app, db_session):
    from app import db
    response = _Response(status_code=200)

    _deliver(response)

    db.session.expire_all()
    log = _log()
    assert log.direction == 'out'
    assert log.activity_type == 'Create'
    assert log.activity_id == 'https://local.example/activities/1'
    assert log.result == 'success'
    assert response.closed is True


def test_an_activity_without_a_context_is_given_the_default_one(app, db_session):
    """Read from the stored activity_json, because the body dict is the caller's."""
    import json
    from app import db

    _deliver(_Response(), body={'type': 'Follow', 'id': 'https://local.example/activities/2'})

    db.session.expire_all()
    sent = json.loads(_log().activity_json)
    assert '@context' in sent


def test_an_activity_that_brings_its_own_context_keeps_it(app, db_session):
    import json
    from app import db

    _deliver(_Response(), body={'type': 'Follow', 'id': 'https://local.example/activities/3',
                                '@context': ['https://example.test/ns']})

    db.session.expire_all()
    assert json.loads(_log().activity_json)['@context'] == ['https://example.test/ns']


def test_an_activity_with_no_type_is_logged_with_an_empty_type(app, db_session):
    from app import db

    _deliver(_Response(), body={'id': 'https://local.example/activities/4'})

    db.session.expire_all()
    assert _log().activity_type == ''


@pytest.mark.parametrize('uri', ['', None])
def test_an_empty_destination_is_a_failure_without_a_request(app, db_session, uri):
    from app import db

    signed = _deliver(_Response(), uri=uri)

    db.session.expire_all()
    log = _log()
    assert log.result == 'failure'
    assert log.exception_message == 'empty uri'
    assert signed.call_count == 0


@pytest.mark.parametrize('status', [201, 202, 204, 299])
def test_every_2xx_is_a_success_that_says_so(app, db_session, status):
    """Every 2xx means the peer took it (RFC 9110 section 15.3), not only 200, 202 and 204. The code after the URI is
    all that tells it from a 200, and nothing is queued to be sent again."""
    from app import db

    with patch_refusals() as (delivery_refusal, relay_refusal):
        _deliver(_Response(status_code=status))

    db.session.expire_all()
    log = _log()
    assert log.result == 'success'
    assert log.exception_message.endswith(f'https://remote.example/inbox {status}')
    assert SendQueue.query.count() == 0
    assert delivery_refusal.call_count == relay_refusal.call_count == 0


def test_a_200_carries_no_code_in_its_message(app, db_session):
    from app import db

    _deliver(_Response(status_code=200))

    db.session.expire_all()
    assert _log().exception_message == 'https://remote.example/inbox'


@pytest.mark.parametrize('status', [199, 300, 304])
def test_a_code_outside_2xx_is_not_a_success(app, db_session, status):
    from app import db

    _deliver(_Response(status_code=status, text='no'))

    db.session.expire_all()
    log = _log()
    assert log.result == 'failure'
    assert log.exception_message.startswith(f'{status}: no - ')


def patch_refusals():
    """record_delivery_refusal and record_relay_refusal doubled, both at once."""
    from contextlib import contextmanager
    from unittest.mock import patch

    @contextmanager
    def both():
        with patch('app.activitypub.signature.record_delivery_refusal') as delivery_refusal, \
                patch('app.activitypub.signature.record_relay_refusal') as relay_refusal:
            yield delivery_refusal, relay_refusal
    return both()


def test_a_plain_error_code_is_a_failure_carrying_the_body(app, db_session):
    from app import db

    _deliver(_Response(status_code=403, text='forbidden'))

    db.session.expire_all()
    log = _log()
    assert log.result == 'failure'
    assert log.exception_message.startswith('403: forbidden')
    assert log.exception_message.endswith('https://remote.example/inbox')


@pytest.mark.parametrize('status', [400, 403, 404])
def test_an_html_page_answering_a_client_error_is_ignored_rather_than_failed(app, db_session, status):
    """A peer answering an inbox POST with a login or error page is not a federation failure worth keeping: flaky
    instances do it. It is logged as 'ignored', without its markup, and nothing is queued."""
    from app import db

    _deliver(_Response(status_code=status, text='<!DOCTYPE html><html>log in</html>'), retries=2)

    db.session.expire_all()
    log = _log()
    assert log.result == 'ignored'
    assert log.exception_message == f'{status}: HTML instead of JSON response - https://remote.example/inbox'
    assert SendQueue.query.count() == 0


@pytest.mark.parametrize('status', [429, 500, 502, 503, 504])
def test_an_html_page_answering_a_server_error_is_retried_like_any_other(app, db_session, status):
    """The status code decides, not the body's media type (RFC 9110 section 15.6; 503 is temporary, 15.6.4): a reverse
    proxy or CDN in front of a briefly down peer almost always answers with an HTML page. It is queued with the same
    backoff as a JSON 5xx, and logged without its markup."""
    from app import db

    _deliver(_Response(status_code=status, text='<!DOCTYPE html><html>Bad gateway</html>'), retries=2)

    db.session.expire_all()
    log = _log()
    assert log.result == 'failure'
    assert log.exception_message == f'{status}: HTML instead of JSON response - https://remote.example/inbox'
    queued = SendQueue.query.one()
    assert queued.destination == 'https://remote.example/inbox'
    assert queued.retries == 2
    assert queued.retry_reason == log.exception_message


def test_a_community_with_no_followers_there_has_its_membership_repaired(app, db_session):
    """That instance's members of the community go; a user of another instance keeps their membership."""
    from app import db
    from app.models import CommunityMember
    from tests.factories import make_community, make_instance, make_user

    local = make_instance('test.piefed.local', software='piefed')
    burn = make_user(local, 'burnseat', local=True)
    assert burn.id == 1
    remote_instance = make_instance('remote.example', software='lemmy')
    other_instance = make_instance('elsewhere.example', software='lemmy')
    community = make_community('microblogs')
    community.private_key = 'a-key'
    theirs = make_user(remote_instance, 'theirs', local=False)
    elsewhere = make_user(other_instance, 'elsewhere', local=False)
    db.session.add(CommunityMember(user_id=theirs.id, community_id=community.id))
    db.session.add(CommunityMember(user_id=elsewhere.id, community_id=community.id))
    db.session.commit()

    _deliver(_Response(status_code=400, text='{"error":"community_has_no_followers"}'))

    db.session.expire_all()
    remaining = [m.user_id for m in CommunityMember.query.all()]
    assert theirs.id not in remaining
    assert elsewhere.id in remaining


def test_a_banned_sender_is_handed_to_the_ban_processor(app, db_session):
    from unittest.mock import patch
    from app import db

    with patch('app.activitypub.signature.process_banned_message') as processor:
        _deliver(_Response(status_code=400, text='{"error":"person_is_banned_from_site"}',
                           payload={'error': 'person_is_banned_from_site'}))

    db.session.expire_all()
    assert processor.call_count == 1
    assert processor.call_args.args[0] == {'error': 'person_is_banned_from_site'}
    assert processor.call_args.args[1] == 'remote.example'


GONE_INBOX = 'https://remote.example/u/gone/inbox'


def _queue(destination, domain):
    db.session.add(SendQueue(destination=destination, destination_domain=domain, actor='a', private_key='k',
                             payload='{}', retries=0, send_after=utcnow()))


def test_a_410_marks_only_that_inbox_gone_and_empties_only_its_queue(app, db_session):
    """Gone is the inbox's answer about itself (RFC 9110 section 15.5.11): one deleted account's personal inbox must not
    end federation with its host. The instance stays live, and another inbox on it keeps its queue."""
    from app.activitypub.signature import inbox_gone
    from app.models import Instance
    from tests.factories import make_instance, make_user

    local = make_instance('test.piefed.local', software='piefed')
    assert make_user(local, 'burnseat', local=True).id == 1
    peer = make_instance('remote.example', software='lemmy')
    _queue(GONE_INBOX, 'remote.example')
    _queue('https://remote.example/inbox', 'remote.example')
    _queue('https://elsewhere.example/inbox', 'elsewhere.example')
    db.session.commit()

    _deliver(_Response(status_code=410, text='gone'), uri=GONE_INBOX)

    db.session.expire_all()
    assert db.session.get(Instance, peer.id).gone_forever is False
    assert sorted(q.destination for q in SendQueue.query.all()) == ['https://elsewhere.example/inbox',
                                                                     'https://remote.example/inbox']
    assert inbox_gone(GONE_INBOX) is True
    assert inbox_gone('https://remote.example/inbox') is False
    assert _log().result == 'failure'


def test_a_gone_inbox_gets_no_more_deliveries_but_its_instance_does(app, db_session):
    """The next activity for it is logged as not sent, with no request and nothing queued, while an activity for another
    inbox on the same instance is still sent."""
    from app.activitypub.signature import mark_inbox_gone
    from app.models import ActivityPubLog

    mark_inbox_gone(GONE_INBOX)

    signed = _deliver(_Response(status_code=200), uri=GONE_INBOX)
    assert signed.call_count == 0
    log = ActivityPubLog.query.one()
    assert (log.result, log.exception_message) == ('failure', f'inbox gone (410), not sent: {GONE_INBOX}')
    assert log.activity_id == 'https://local.example/activities/1'
    assert SendQueue.query.count() == 0

    sent = _deliver(_Response(status_code=200), uri='https://remote.example/inbox')
    assert sent.call_count == 1


def test_an_async_delivery_to_a_gone_inbox_is_left_out(app, db_session):
    """publish_async_posts hands deliveries to the notifs service, which does not go through post_request, so it
    leaves a gone inbox out itself."""
    import json
    from unittest.mock import patch
    from app.activitypub.signature import mark_inbox_gone, publish_async_posts

    mark_inbox_gone(GONE_INBOX)
    with patch('app.redis_client.publish') as publish:
        publish_async_posts([(GONE_INBOX, {'h': '1'}, b'{}'), ('https://remote.example/inbox', {'h': '2'}, b'{}')])

    assert json.loads(publish.call_args.args[1])['urls'] == ['https://remote.example/inbox']


def test_a_redis_failure_never_stops_a_delivery(app, db_session):
    """Remembering a gone inbox is best effort: a Redis that cannot be read reads as not gone, so the activity
    is delivered, and one that cannot be written is logged rather than raised out of the task."""
    from unittest.mock import patch
    import redis
    from app.activitypub.signature import inbox_gone, mark_inbox_gone

    with patch('app.redis_client.exists', side_effect=redis.ConnectionError('down')):
        assert inbox_gone(GONE_INBOX) is False
    with patch('app.redis_client.set', side_effect=redis.ConnectionError('down')):
        mark_inbox_gone(GONE_INBOX)
    assert inbox_gone(GONE_INBOX) is False


def test_a_418_from_an_instance_with_no_row_still_empties_its_queue(app, db_session):
    _queue('https://remote.example/inbox', 'remote.example')
    db.session.commit()

    _deliver(_Response(status_code=418, text='teapot'))

    db.session.expire_all()
    assert SendQueue.query.count() == 0


def test_a_418_marks_the_whole_instance_gone_and_empties_its_queue(app, db_session):
    """418 is not a resource status (RFC 9110 section 15.5.19, unassigned): a server answers it to refuse this instance
    as a whole, so nothing is ever sent there again. Another domain's queue is kept."""
    from app.models import Instance
    from tests.factories import make_instance, make_user

    local = make_instance('test.piefed.local', software='piefed')
    assert make_user(local, 'burnseat', local=True).id == 1
    gone = make_instance('remote.example', software='lemmy')
    _queue('https://remote.example/inbox', 'remote.example')
    _queue('https://elsewhere.example/inbox', 'elsewhere.example')
    db.session.commit()

    _deliver(_Response(status_code=418, text='teapot'))

    db.session.expire_all()
    assert db.session.get(Instance, gone.id).gone_forever is True
    assert [q.destination_domain for q in SendQueue.query.all()] == ['elsewhere.example']


@pytest.mark.parametrize('failure', [
    httpx.ConnectError('connection refused'),
    httpx.ConnectTimeout('connection refused'),
    httpx.HTTPError('connection refused'),
])
def test_a_transport_failure_is_logged_and_retried_like_a_5xx(app, db_session, failure):
    """A peer that refuses connections gets the same backoff as one that answers 502. The plain `httpx.HTTPError` row is
    what production raises: `signed_request` re-wraps every httpx error as one."""
    post_request_retries = 3
    _deliver(raises=failure, retries=post_request_retries)

    db.session.expire_all()
    log = _log()
    assert log.result == 'failure'
    # The exception's own text, or an operator would see only 'could not send:'.
    assert log.exception_message == 'could not send:connection refused'
    queued = SendQueue.query.one()
    assert queued.destination == 'https://remote.example/inbox'
    assert queued.retries == post_request_retries
    assert queued.retry_reason == 'could not send:connection refused'


def test_a_failure_before_sending_is_not_retried(app, db_session):
    """Only transport failures are retried: a URI that `signed_request` refuses will be refused again next time."""
    _deliver(raises=ValueError('URI is invalid'))

    db.session.expire_all()
    assert _log().result == 'failure'
    assert SendQueue.query.count() == 0


@pytest.mark.parametrize('status', [429, 500, 503])
def test_a_retryable_code_is_queued_with_exponential_backoff(app, db_session, status):
    from app import db
    from app.models import SendQueue

    _deliver(_Response(status_code=status, text='later'), retries=3)

    db.session.expire_all()
    queued = SendQueue.query.one()
    assert queued.destination == 'https://remote.example/inbox'
    assert queued.destination_domain == 'remote.example'
    assert queued.actor == 'https://local.example/u/alice#main-key'
    assert queued.retries == 3
    assert queued.retry_reason.startswith(f'{status}: later')


def test_the_backoff_is_capped_at_four_hours(app, db_session):
    """Ten doublings of a minute would be seventeen hours without the cap."""
    from datetime import datetime, timedelta
    from app import db
    from app.models import SendQueue

    _deliver(_Response(status_code=500, text='later'), retries=10)

    db.session.expire_all()
    queued = SendQueue.query.one()
    assert queued.send_after <= utcnow() + timedelta(seconds=15361)
    assert queued.send_after >= utcnow() + timedelta(seconds=15000)


def test_a_retryable_code_on_another_content_type_is_not_queued(app, db_session):
    """The queue is for activity delivery only."""
    from app import db
    from app.models import SendQueue

    _deliver(_Response(status_code=500, text='later'), content_type='application/ld+json')

    db.session.expire_all()
    assert SendQueue.query.count() == 0


def test_the_http_date_defaults_to_now_and_accepts_an_epoch(app):
    from app.activitypub.signature import http_date

    assert http_date(0) == 'Thu, 01 Jan 1970 00:00:00 GMT'
    assert http_date().endswith('GMT')


def test_an_ld_date_is_parsed_without_microseconds_and_none_stays_none(app):
    """Peers differ on whether they send microseconds, and a comparison with a stored value has to agree."""
    from app.activitypub.signature import format_ld_date, parse_ld_date

    parsed = parse_ld_date('2026-09-18T12:34:56.789000Z')

    assert parsed.microsecond == 0
    assert parsed.year == 2026 and parsed.hour == 12
    assert parse_ld_date(None) is None
    assert format_ld_date(parsed).endswith('Z')


def test_an_ld_date_past_year_9999_is_a_value_error():
    """isoparse rolls hour 24 of 9999-12-31 into year 10000, an OverflowError. Unreadable dates are a ValueError, as any
    other is."""
    from app.activitypub.signature import parse_ld_date

    with pytest.raises(ValueError):
        parse_ld_date('9999-12-31T24:00:00')


def test_a_delivery_goes_through_celery_unless_debug_or_told_otherwise(app):
    from unittest.mock import patch
    from app.activitypub.signature import send_post_request

    with patch('app.activitypub.signature.post_request') as task:
        send_post_request('https://remote.example/inbox', {'id': 'x'}, 'k', 'kid',
                          new_task=True)
        assert task.delay.call_count == 1
        assert task.call_count == 0
        assert task.delay.call_args.kwargs['uri'] == 'https://remote.example/inbox'

    with patch('app.activitypub.signature.post_request') as task:
        send_post_request('https://remote.example/inbox', {'id': 'x'}, 'k', 'kid',
                          new_task=False)
        assert task.call_count == 1
        assert task.delay.call_count == 0


def test_a_deserialized_key_is_cached_and_reused(app):
    """The very same object, because equality would pass with no cache at all."""
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, public_key = RsaKeys.generate_keypair()
    HttpSignature._private_key_cache.clear()
    HttpSignature._public_key_cache.clear()

    first = HttpSignature._get_private_key_instance(private_key)
    second = HttpSignature._get_private_key_instance(private_key)
    public_first = HttpSignature._get_public_key_instance(public_key)
    public_second = HttpSignature._get_public_key_instance(public_key)

    assert first is second
    assert public_first is public_second
    assert len(HttpSignature._private_key_cache) == 1
    assert len(HttpSignature._public_key_cache) == 1


@pytest.mark.parametrize('cache_name, loader', [
    ('_private_key_cache', '_get_private_key_instance'),
    ('_public_key_cache', '_get_public_key_instance'),
])
def test_a_full_key_cache_drops_its_older_half(app, cache_name, loader):
    """The eviction runs on a miss against a full cache. The cache is filled with placeholders, because deserializing
    real RSA keys would be slow and the eviction never looks at the values."""
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, public_key = RsaKeys.generate_keypair()
    cache = getattr(HttpSignature, cache_name)
    cache.clear()
    for i in range(HttpSignature._cache_max_size):
        cache[f'placeholder-{i}'] = object()

    getattr(HttpSignature, loader)(private_key if 'private' in cache_name else public_key)

    # Half the placeholders are gone, and the real entry was added.
    assert len(cache) == HttpSignature._cache_max_size // 2 + 1
    assert 'placeholder-0' not in cache
    assert f'placeholder-{HttpSignature._cache_max_size - 1}' in cache
    cache.clear()


def test_the_signing_payload_names_every_header_the_peer_asked_for(app):
    """One request that covers every kind of name: the request target, the two pseudo-headers read out of the Signature
    header, content-type, content-length and an ordinary header."""
    from flask import request
    from app.activitypub.signature import HttpSignature

    signature = 'keyId="https://remote.example/u/bob#main-key",created=1758240000,expires=1758243600'
    with app.test_request_context('/inbox', method='POST', data=b'{}',
                                  headers={'Signature': signature,
                                           'Content-Type': 'application/activity+json',
                                           'Host': 'test.piefed.local'}):
        payload = HttpSignature.headers_from_request(
            request, ['(request-target)', '(created)', '(expires)', 'content-type',
                      'content-length', 'host'])

    assert payload.splitlines() == [
        '(request-target): post /inbox',
        '(created): 1758240000',
        '(expires): 1758243600',
        'content-type: application/activity+json',
        'content-length: 2',
        'host: test.piefed.local',
    ]


@pytest.mark.parametrize('names, missing', [
    (['digest'], 'Signed header digest is not in the request'),
    (['(request-target)', 'date'], 'Signed header date is not in the request'),
    (['(created)'], r'Signature lists \(created\) but has no created'),
    (['(expires)'], r'Signature lists \(expires\) but has no expires'),
])
def test_a_header_the_request_does_not_carry_is_a_format_error(app, names, missing):
    """draft-cavage-12 section 2.3, step 2: a header the signature lists that the request does not carry MUST be an
    error, and so is a listed (created) or (expires) with no such signature parameter."""
    from flask import request
    from app.activitypub.signature import HttpSignature, VerificationFormatError

    with app.test_request_context('/inbox', method='POST', data=b'{}',
                                  headers={'Signature': 'keyId="https://remote.example/u/bob#main-key"'}):
        with pytest.raises(VerificationFormatError, match=missing):
            HttpSignature.headers_from_request(request, names)


def test_a_header_sent_empty_signs_as_empty(app):
    """The other side of the refusal above: a header the request does carry, with an empty value, is signed as
    that empty value, which is what the signer computed over too."""
    from flask import request
    from app.activitypub.signature import HttpSignature

    with app.test_request_context('/inbox', method='POST', data=b'{}', headers={'X-Empty': ''}):
        assert HttpSignature.headers_from_request(request, ['x-empty']) == 'x-empty: '


def test_a_signature_header_missing_an_item_is_a_verification_error(app):
    """The message names the items that were found, which is all an operator has to tell which peer sent what."""
    from app.activitypub.signature import HttpSignature, VerificationError

    with pytest.raises(VerificationError, match='Missing item from details'):
        HttpSignature.parse_signature('keyId="https://remote.example/u/bob#main-key"')


def test_a_uri_with_no_scheme_is_refused_before_anything_is_sent(app):
    from app.activitypub.signature import HttpSignature

    with pytest.raises(ValueError, match='URI does not contain a scheme'):
        HttpSignature.signed_request('remote.example/inbox', {'id': 'x'}, 'k', 'kid')


def test_an_async_request_returns_the_parts_instead_of_sending(app):
    """The pieces go to the notifs service, which performs the request."""
    from unittest.mock import patch
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, _ = RsaKeys.generate_keypair()

    with patch('app.activitypub.signature._capped_request') as client:
        uri, headers, body_bytes = HttpSignature.signed_request(
            'https://remote.example/inbox', {'id': 'x'}, private_key,
            'https://local.example/u/alice#main-key', send_via_async=True)

    assert uri == 'https://remote.example/inbox'
    assert 'Signature' in headers
    assert b'"id": "x"' in body_bytes or b'"id":"x"' in body_bytes
    assert client.call_count == 0


def test_a_document_with_no_signature_section_is_a_format_error(app):
    from app.activitypub.signature import LDSignature, VerificationFormatError

    with pytest.raises(VerificationFormatError, match='Invalid signature section'):
        LDSignature.verify_signature({'id': 'https://remote.example/activities/1'}, 'key')


def test_a_document_signed_with_an_unknown_type_is_a_format_error(app):
    from app.activitypub.signature import LDSignature, VerificationFormatError

    document = {'id': 'https://remote.example/activities/1',
                'signature': {'type': 'Ed25519Signature2018',
                              'creator': 'https://remote.example/u/bob#main-key',
                              'created': '2026-09-18T12:00:00Z',
                              'signatureValue': 'YWJj'}}

    with pytest.raises(VerificationFormatError, match='Unknown signature type'):
        LDSignature.verify_signature(document, 'key')


def test_the_default_context_grows_when_the_site_asks_for_the_full_one(app, monkeypatch):
    """The flag is set through monkeypatch because the `app` fixture is session-scoped: a plain assignment would leave
    FULL_AP_CONTEXT on for every later module on the same worker and change their byte snapshots."""
    from app.activitypub.signature import default_context

    monkeypatch.setitem(app.config, 'FULL_AP_CONTEXT', False)
    assert default_context() == ['https://www.w3.org/ns/activitystreams',
                                 'https://w3id.org/security/v1']

    monkeypatch.setitem(app.config, 'FULL_AP_CONTEXT', True)
    full = default_context()
    assert full[:2] == ['https://www.w3.org/ns/activitystreams',
                        'https://w3id.org/security/v1']
    assert isinstance(full[2], dict) and 'lemmy' in full[2]


@pytest.mark.parametrize('missing', ['community', 'instance'])
def test_the_membership_repair_needs_both_a_community_and_an_instance(app, db_session, missing):
    """Each row leaves out exactly one of the two."""
    from app import db
    from app.activitypub.signature import fix_local_community_membership
    from app.models import CommunityMember
    from app.utils import get_task_session
    from tests.factories import make_community, make_instance, make_user

    local = make_instance('test.piefed.local', software='piefed')
    burn = make_user(local, 'burnseat', local=True)
    assert burn.id == 1
    remote_instance = make_instance('remote.example', software='lemmy')
    community = make_community('microblogs')
    community.private_key = 'a-key'
    member = make_user(remote_instance, 'theirs', local=False)
    db.session.add(CommunityMember(user_id=member.id, community_id=community.id))
    db.session.commit()

    private_key = 'no-such-key' if missing == 'community' else 'a-key'
    uri = ('https://remote.example/inbox' if missing == 'community'
           else 'https://nowhere.example/inbox')
    session = get_task_session()
    try:
        fix_local_community_membership(uri, private_key, session)
        session.commit()
    finally:
        session.close()

    db.session.expire_all()
    assert CommunityMember.query.count() == 1


def _signed_headers(app, private_key, key_id, body=b'{"type": "Create"}', algorithm='rsa-sha256'):
    """The headers signed_request makes, so that verify_request has a real signature to check."""
    from unittest.mock import patch
    from app.activitypub.signature import HttpSignature
    # The destination cannot be a .local host: is_invalid_get_request_uri rejects those unless the app is in debug.
    with patch('app.activitypub.signature._capped_request'):
        uri, headers, sent = HttpSignature.signed_request(
            'https://remote.example/inbox', None, private_key, key_id,
            send_via_async=True)
    return headers


def test_a_request_with_no_signature_header_is_a_format_error(app):
    from flask import request
    from app.activitypub.signature import HttpSignature, VerificationFormatError

    with app.test_request_context('/inbox', method='POST', data=b'{}'):
        with pytest.raises(VerificationFormatError, match='No signature header present'):
            HttpSignature.verify_request(request, 'key')


def test_an_unknown_signature_algorithm_is_refused(app):
    from flask import request
    from app.activitypub.signature import HttpSignature, VerificationFormatError

    header = ('keyId="https://remote.example/u/bob#main-key",algorithm="ed25519",'
              'headers="(request-target) host date",signature="YWJj"')
    with app.test_request_context('/inbox', method='POST', data=b'{}',
                                  headers={'Signature': header}):
        with pytest.raises(VerificationFormatError, match='Unknown signature algorithm'):
            HttpSignature.verify_request(request, 'key')


@pytest.mark.parametrize('algorithm', ['rsa-sha256', 'hs2019'])
def test_a_genuinely_signed_request_verifies_under_both_algorithms(app, monkeypatch, algorithm):
    """Signed with signed_request and verified with verify_request, with a real key pair. The request is signed for
    remote.example, so this instance plays remote.example: a signed Host that is not SERVER_NAME is refused."""
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'remote.example')
    from flask import request
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, public_key = RsaKeys.generate_keypair()
    key_id = 'https://remote.example/u/bob#main-key'
    headers = _signed_headers(app, private_key, key_id)
    headers['Signature'] = headers['Signature'].replace('algorithm="rsa-sha256"',
                                                        f'algorithm="{algorithm}"')

    # POST, because (request-target) carries the method.
    with app.test_request_context('/inbox', method='POST', headers=headers):
        assert HttpSignature.verify_request(request, public_key) is True


def test_a_signature_from_the_wrong_key_is_a_mismatch(app):
    """It fails as a VerificationError, not as a crash."""
    from flask import request
    from app.activitypub.signature import HttpSignature, RsaKeys, VerificationError

    private_key, _ = RsaKeys.generate_keypair()
    _, other_public_key = RsaKeys.generate_keypair()
    headers = _signed_headers(app, private_key, 'https://remote.example/u/bob#main-key')

    with app.test_request_context('/inbox', method='POST', headers=headers):
        with pytest.raises(VerificationError, match='Signature mismatch'):
            HttpSignature.verify_request(request, other_public_key)


def test_an_invalid_get_uri_is_refused(app):
    """is_invalid_get_request_uri is patched, because which URIs it rejects is its own business."""
    from unittest.mock import patch
    from app.activitypub.signature import HttpSignature

    with patch('app.activitypub.signature.is_invalid_get_request_uri', return_value=True):
        with pytest.raises(ValueError, match='URI is invalid'):
            HttpSignature.signed_request('https://remote.example/inbox', {'id': 'x'},
                                         'k', 'kid')


def test_a_get_request_signs_no_body_and_asks_for_json_ld(app):
    """No digest, an Accept header and an empty payload."""
    from unittest.mock import patch
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, _ = RsaKeys.generate_keypair()

    with patch('app.activitypub.signature._capped_request'):
        uri, headers, body_bytes = HttpSignature.signed_request(
            'https://remote.example/outbox', None, private_key, 'kid',
            method='get', send_via_async=True)

    assert body_bytes == b''
    assert 'Digest' not in headers
    assert headers['Accept'] == AP_FETCH_ACCEPT


@pytest.mark.parametrize('failure', [httpx.ConnectError('refused'), httpx.InvalidURL('bad url')])
def test_a_transport_error_is_reraised_with_the_url(app, http_mock, failure):
    """The rewrapped error names the URL for the log. InvalidURL comes back from _capped_request as RequestNotSendable,
    which carries no request: the URL is then the one asked for."""
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, _ = RsaKeys.generate_keypair()
    http_mock.post('https://remote.example/inbox').mock(side_effect=failure)

    with pytest.raises(httpx.HTTPError, match='HTTP Exception for https://remote.example/inbox') as raised:
        HttpSignature.signed_request('https://remote.example/inbox', {'id': 'x'},
                                     private_key, 'kid')
    # an unsendable request stays one through the rewrap, so post_request does not requeue it
    assert isinstance(raised.value, RequestNotSendable) == isinstance(failure, httpx.InvalidURL)


@pytest.mark.parametrize('status', [400, 403, 404, 410, 418, 500])
@pytest.mark.parametrize('method', ['post', 'POST'])
def test_a_status_is_always_returned_rather_than_raised(app, http_mock, status, method):
    """post_request reads the 4xx answers: 410 marks the inbox gone and 418 the whole peer, and a 400 can repair a
    community's membership or process a ban. A raise here would be logged as 'could not send' and do none of that."""
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, public_key = RsaKeys.generate_keypair()
    http_mock.post('https://remote.example/inbox').respond(status, content=b'body')

    result = HttpSignature.signed_request('https://remote.example/inbox',
                                          {'id': 'x'}, private_key, 'kid',
                                          method=method)

    assert (result.status_code, result.content) == (status, b'body')
    # Whatever case the caller gives, the signed method is lowercase (draft-cavage section 2.3).
    sent = http_mock.calls.last.request
    assert parse_signature_header(sent.headers['Signature'])['headers'].startswith('(request-target) host')
    assert _verifies_as(sent, public_key, '(request-target): post /inbox')


def test_a_signed_get_is_the_same_request_without_a_body(app):
    """signed_get_request only signs -- a None body, the get method, send_via_async -- and sends the signer's
    headers through _capped_get, whose Response it returns.
    """
    from unittest.mock import patch
    from app.activitypub.signature import signed_get_request

    with patch('app.activitypub.signature.HttpSignature.signed_request') as signed, \
            patch('app.activitypub.signature._capped_get') as fetch:
        signed.return_value = ('https://remote.example/u/bob', {'Signature': 'sig'}, b'')
        fetch.return_value = _Response(200)
        result = signed_get_request('https://remote.example/u/bob', 'k', 'kid')

    assert result is fetch.return_value
    assert signed.call_args.args[1] is None
    assert signed.call_args.kwargs['method'] == 'get'
    assert signed.call_args.kwargs['send_via_async'] is True
    assert fetch.call_args.args == ('https://remote.example/u/bob',)
    assert fetch.call_args.kwargs == {'headers': {'Signature': 'sig'}, 'timeout': 10}


def test_an_ld_signature_round_trips(app, no_network_ld_signing):
    """Creation checked against verification. `no_network_ld_signing`, because jsonld.normalize resolves the document's
    `@context` through pyld's loader, and respx does not intercept what that sends."""
    from app.activitypub.signature import LDSignature, RsaKeys

    private_key, public_key = RsaKeys.generate_keypair()
    document = {'@context': 'https://www.w3.org/ns/activitystreams',
                'id': 'https://local.example/activities/1', 'type': 'Create',
                'actor': 'https://local.example/u/alice'}

    signature = LDSignature.create_signature(document, private_key,
                                             'https://local.example/u/alice#main-key')
    signed_document = dict(document, signature=signature)

    assert signature['type'] == 'RsaSignature2017'
    assert LDSignature.verify_signature(signed_document, public_key) is None
    # The fixture yields the URLs it served: an empty list would mean the loader was bypassed.
    assert no_network_ld_signing


def test_an_ld_signature_made_with_another_key_is_a_mismatch(app,
                                                             no_network_ld_signing):
    from app.activitypub.signature import LDSignature, RsaKeys, VerificationError

    private_key, _ = RsaKeys.generate_keypair()
    _, other_public_key = RsaKeys.generate_keypair()
    document = {'@context': 'https://www.w3.org/ns/activitystreams',
                'id': 'https://local.example/activities/1', 'type': 'Create'}
    signature = LDSignature.create_signature(document, private_key, 'kid')

    with pytest.raises(VerificationError, match='Signature mismatch'):
        LDSignature.verify_signature(dict(document, signature=signature), other_public_key)


def test_an_unknown_instance_returning_gone_logs_without_a_row_to_flag(app, db_session):
    """An instance this server has never recorded still has its failure logged, and nothing raises."""
    from app import db
    from app.models import Instance

    _deliver(_Response(status_code=410, text='gone'))

    db.session.expire_all()
    assert Instance.query.filter_by(domain='remote.example').count() == 0
    assert _log().result == 'failure'


def test_a_task_that_cannot_log_rolls_back_and_reraises(app, db_session):
    """json.dumps cannot serialise the body, which raises before the log row is added."""
    from app.models import ActivityPubLog

    with pytest.raises(TypeError):
        _deliver(_Response(), body={'type': 'Create', 'id': 'https://local.example/activities/1',
                                    'unserialisable': object()})

    assert ActivityPubLog.query.count() == 0


@pytest.mark.parametrize('body', [None, {'type': 'Create'}, {'type': 'Create', 'id': None}])
def test_an_activity_with_no_id_is_logged_as_a_failure_and_not_sent(app, db_session, body):
    """Neither a missing body nor a body with no id can be delivered, and the log row is the only trace of it."""
    signed = _deliver(_Response(), body=body)

    signed.assert_not_called()
    log = _log()
    assert log.result == 'failure'
    assert log.exception_message == 'no activity id, not sent: https://remote.example/inbox'


def test_an_unknown_digest_algorithm_is_refused(app):
    """No caller passes an algorithm, so only a direct call gets here."""
    from app.activitypub.signature import HttpSignature

    with pytest.raises(ValueError, match='Unknown digest algorithm sha-512'):
        HttpSignature.calculate_digest(b'{}', algorithm='sha-512')


def test_a_body_that_already_carries_a_context_is_signed_unchanged(app):
    """signed_request has its own copy of post_request's context check."""
    from unittest.mock import patch
    import json
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, _ = RsaKeys.generate_keypair()
    body = {'id': 'x', '@context': ['https://example.test/ns']}

    with patch('app.activitypub.signature._capped_request'):
        uri, headers, body_bytes = HttpSignature.signed_request(
            'https://remote.example/inbox', body, private_key, 'kid', send_via_async=True)

    assert json.loads(body_bytes)['@context'] == ['https://example.test/ns']


@pytest.mark.parametrize('scenario', ['unknown status', 'transport failure'])
def test_debug_logging_names_the_destination(app, db_session, scenario):
    from unittest.mock import patch
    import httpx

    app.debug = True
    try:
        with patch.object(app.logger, 'error') as logged:
            if scenario == 'unknown status':
                _deliver(_Response(status_code=451, text='unavailable for legal reasons'))
            else:
                _deliver(raises=httpx.ConnectError('refused'))
    finally:
        app.debug = False

    message = logged.call_args.args[0]
    assert 'https://remote.example/inbox' in message
    if scenario == 'unknown status':
        assert message.startswith('Response code for post attempt to')
        assert '451' in message
    else:
        assert message.startswith('Exception while sending post to')


def test_a_date_an_hour_and_a_half_in_the_FUTURE_is_refused(app):
    """The window is on both sides of now, so a peer with a skewed or forged clock does not pass."""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from flask import request
    from app.activitypub.signature import HttpSignature, VerificationFormatError
    ahead = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=90))

    with _inbox_request(app, {'Date': ahead}):
        with pytest.raises(VerificationFormatError, match='Date is too far away'):
            HttpSignature.precheck(request)


def test_a_debug_server_sends_in_process_even_when_a_task_was_asked_for(app):
    """new_task is left True, as a normal caller passes it, so only debug can decide."""
    from unittest.mock import patch
    from app.activitypub.signature import send_post_request

    app.debug = True
    try:
        with patch('app.activitypub.signature.post_request') as task:
            send_post_request('https://remote.example/inbox', {'id': 'x'}, 'k', 'kid',
                              new_task=True)
    finally:
        app.debug = False

    assert task.call_count == 1
    assert task.delay.call_count == 0


def test_the_ban_handler_runs_only_for_a_400(app, db_session):
    """The same body under a 403 must not reach the handler."""
    from unittest.mock import patch
    from app import db

    with patch('app.activitypub.signature.process_banned_message') as processor:
        _deliver(_Response(status_code=403, text='{"error":"person_is_banned_from_site"}',
                           payload={'error': 'person_is_banned_from_site'}))

    db.session.expire_all()
    assert processor.call_count == 0
    assert _log().result == 'failure'


def test_a_client_error_on_a_GET_is_returned_rather_than_raised(app, http_mock):
    """The caller gets the status and the body of a 4xx answer, not an exception."""
    from app.activitypub.signature import HttpSignature, RsaKeys

    private_key, _ = RsaKeys.generate_keypair()
    http_mock.get('https://remote.example/u/bob').respond(400, content=b'nope')

    result = HttpSignature.signed_request('https://remote.example/u/bob', None,
                                          private_key, 'kid', method='get')

    assert (result.status_code, result.content) == (400, b'nope')


def _network_down(monkeypatch):
    """Every `requests` call fails as a dropped connection does (ConnectionError), and is recorded."""
    import requests
    attempted = []

    def _refuse(self, method, url, *args, **kwargs):
        attempted.append(url)
        raise requests.exceptions.ConnectionError('Remote end closed connection without response')

    monkeypatch.setattr(requests.Session, 'request', _refuse)
    return attempted


def test_ld_signing_resolves_the_standard_contexts_without_the_network(app, monkeypatch):
    """The document loader serves activitystreams and security/v1 from bundled copies, so a check does not depend on
    w3id.org. `no_network_ld_signing` is left out on purpose: this tests the loader production installs."""
    from app.activitypub.signature import LDSignature, RsaKeys, default_context

    attempted = _network_down(monkeypatch)
    private_key, public_key = RsaKeys.generate_keypair()
    document = {'@context': default_context(),
                'id': 'https://local.example/activities/1', 'type': 'Create',
                'actor': 'https://local.example/u/alice'}

    signature = LDSignature.create_signature(document, private_key,
                                             'https://local.example/u/alice#main-key')

    assert LDSignature.verify_signature(dict(document, signature=signature), public_key) is None
    assert attempted == []


def test_an_unknown_context_is_refused_without_fetching_it(app, monkeypatch):
    """A context URL with no bundled copy is never fetched: the sender
    chooses @context, so fetching it would let any actor make this server
    GET an arbitrary URL (SSRF) before its signature is even checked. The
    document is refused as a format error (400) instead."""
    from app.activitypub.signature import LDSignature, VerificationFormatError

    attempted = _network_down(monkeypatch)
    document = {'@context': ['https://www.w3.org/ns/activitystreams',
                             'http://169.254.169.254/latest/meta-data/'],
                'id': 'https://remote.example/activities/1', 'type': 'Create',
                'signature': {'type': 'RsaSignature2017', 'creator': 'kid',
                              'created': '2026-10-09T00:00:00Z', 'signatureValue': ''}}

    with pytest.raises(VerificationFormatError, match='169.254.169.254'):
        LDSignature.verify_signature(document, 'unused')
    assert attempted == []


def test_a_document_pyld_cannot_normalize_is_a_format_error(app, monkeypatch):
    """It is answered 400; pyld's own JsonLdError would be a 500."""
    from app.activitypub.signature import LDSignature, VerificationFormatError

    _network_down(monkeypatch)
    document = {'@context': 'https://www.w3.org/ns/activitystreams', 'id': 'https://remote.example/activities/1',
                'contentMap': {'en': 5},
                'signature': {'type': 'RsaSignature2017', 'creator': 'kid',
                              'created': '2026-10-09T00:00:00Z', 'signatureValue': ''}}

    with pytest.raises(VerificationFormatError, match='Could not normalize'):
        LDSignature.verify_signature(document, 'unused')


def _actor_body(actor):
    return {'type': 'Block', 'id': 'https://test.piefed.local/activities/block/1', 'actor': actor}


@pytest.mark.parametrize('actor', [
    'https://127.0.0.1:8030/u/alice',              # an account stored while the site ran on a loopback address
    'https://test.piefed.local:8030/u/alice',      # our host on a port that is not ours
    'https://remote.example/u/alice',              # another server's account
    {'id': 'https://127.0.0.1:8030/u/alice'},      # the actor embedded, by its id
    {'type': 'Person'},                            # embedded with no id
    ['https://test.piefed.local/u/alice'],         # not an actor at all
    None, '', 42,
])
def test_an_activity_whose_actor_is_not_on_a_domain_of_ours_is_logged_and_not_sent(app, db_session, actor):
    """A peer checks that an activity's id and actor share a domain; one whose actor is not ours is refused by every
    Lemmy server ("Domains do not match") and names a host we never federate as. It fails here, once, logged."""
    signed = _deliver(_Response(), body=_actor_body(actor))

    signed.assert_not_called()
    log = _log()
    assert log.result == 'failure'
    assert log.activity_type == 'Block'
    assert log.activity_id == 'https://test.piefed.local/activities/block/1'
    assert log.exception_message == 'actor not on a domain of ours, not sent: https://remote.example/inbox'


@pytest.mark.parametrize('actor', ['https://test.piefed.local/u/alice', 'https://TEST.piefed.local/u/alice',
                                   {'id': 'https://test.piefed.local/u/alice', 'type': 'Person'},
                                   'https://test.piefed.local/actor', 'https://shop.example/u/alice'])
def test_an_activity_whose_actor_is_ours_is_sent(app, db_session, actor):
    """The primary domain (SERVER_NAME) and every hosted domain, by URL or embedded actor, in any case."""
    from app.models import SiteDomain
    from app.storefront import clear_domain_cache
    db.session.add(SiteDomain(domain='shop.example', scheme='https'))
    db.session.commit()
    clear_domain_cache()
    try:
        signed = _deliver(_Response(status_code=200), body=_actor_body(actor))
    finally:
        clear_domain_cache()

    signed.assert_called_once()
    assert _log().result == 'success'


@pytest.mark.parametrize('actor, sent', [('https://127.0.0.1:8030/u/alice', False), ({'id': 'https://remote.example/u/a'}, False),
                                         (None, False), ('https://test.piefed.local/u/alice', True)])
def test_the_async_channel_sends_nothing_whose_actor_is_not_ours(app, db_session, actor, sent):
    """publish_async_posts (votes) does not go through post_request, so it refuses such an activity itself."""
    import json
    from unittest.mock import patch
    from app.activitypub.signature import publish_async_posts

    body = json.dumps({'type': 'Like', 'id': 'https://test.piefed.local/activities/like/1', 'actor': actor}).encode()
    with patch('app.redis_client.publish') as publish, patch.object(app.logger, 'warning') as warning:
        publish_async_posts([('https://remote.example/inbox', {'h': '1'}, body)])

    assert publish.called is sent
    assert warning.called is not sent
    if not sent:
        assert warning.call_args.args[0] == ('actor not on a domain of ours, not sent: '
                                             'https://test.piefed.local/activities/like/1')


def test_the_async_channel_with_nothing_to_send_publishes_nothing(app, db_session):
    from unittest.mock import patch
    from app.activitypub.signature import publish_async_posts

    with patch('app.redis_client.publish') as publish:
        publish_async_posts([])

    publish.assert_not_called()
