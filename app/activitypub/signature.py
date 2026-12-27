# code in this file was originally from Takahe https://github.com/jointakahe/takahe
#
# Copyright 2022 Andrew Godwin
#
# Redistribution and use in source and binary forms, with or without modification,
# are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
# list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
# this list of conditions and the following disclaimer in the documentation and/or
# other materials provided with the distribution.
#
# 3. Neither the name of the copyright holder nor the names of its contributors
# may be used to endorse or promote products derived from this software without
# specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR
# ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
# (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON
# ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
# SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import formatdate, parsedate_to_datetime
from typing import Literal, TypedDict, cast
from urllib.parse import urlparse, urlsplit

import pendulum
import httpx
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from dateutil import parser
from flask import Request, current_app
from furl import furl
from pyld import jsonld
from sqlalchemy import text

import app.extensions as app_pkg
from app.extensions import celery, db
from app.activitypub import signature_rfc9421 as rfc9421
from app.activitypub.ld_contexts import LDCoverageError, PYFEDI_CONTEXT_TERMS, check_ld_coverage, ld_document_loader, \
    strip_empty_values
from app.activitypub.signature_errors import KeyMismatchError, KeyRefetchable, UnusableKeyError, VerificationError, \
    VerificationFormatError  # VerificationError and VerificationFormatError are re-exported
from app.constants import AP_FETCH_ACCEPT, DATETIME_MS_FORMAT
from app.discovery.instance_answers import record_delivery_refusal
from app.federation_urls import MissingInstanceKey, federating_domain_of_url, instance_actor_signing
from app.local_only import refused_outbound
from app.relays.refusals import record_relay_refusal
from app.rsa_keys import RsaKeys  # noqa: F401  (re-exported: RsaKeys has always been imported from here)
from app.delivery_health import record_delivery
from app.storefront import acting_domain, primary_domain, domain_base_url, domain_for_host, domain_rows, is_hosted_uri
from app.models import utcnow, ActivityPubLog, Community, Instance, CommunityMember, User, SendQueue
from app.ap_values import _as_text, public_key_pem
from app.utils import get_request_capped, get_task_session, is_invalid_get_request_uri
from app.capped_fetch import HOSTED_FETCH_STATUS, RequestNotSendable, ResponseTooLarge, _capped_get, _capped_request, \
    user_agent
from app.activitypub.actor_lookup import find_actor_by_url, validate_remote_actor
from app.activitypub.objects import host_of


def http_date(epoch_seconds=None):
    if epoch_seconds is None:
        epoch_seconds = pendulum.now('UTC').timestamp()
    return formatdate(epoch_seconds, usegmt=True)  # takahe uses formatdate so let's try that
    # formatted_date = pendulum.from_timestamp(epoch_seconds).format('ddd, DD MMM YYYY HH:mm:ss ZZ', locale='en_US')     # mastodon does not like this
    # return formatted_date


def format_ld_date(value: datetime) -> str:
    # We chop the timestamp to be identical to the timestamps returned by
    # Mastodon's API, because some clients like Toot! (for iOS) are especially
    # picky about timestamp parsing.
    return f"{value.strftime(DATETIME_MS_FORMAT)[:-4]}Z"


def parse_http_date(http_date_str):
    return parsedate_to_datetime(http_date_str)


def parse_ld_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return parser.isoparse(value).replace(microsecond=0)
    except OverflowError:   # hour 24 of 9999-12-31 rolls past the last representable day
        raise ValueError(f'LD date out of range: {value!r}') from None


def send_post_request(uri: str, body: dict | None, private_key: str, key_id: str,
                      content_type: str = "application/activity+json",
                      method: Literal["get", "post"] = "post", timeout: int = 10, retries: int = 0, new_task=True):
    # post_request refuses a local-only activity, once per delivery, on either path
    if current_app.debug or new_task is False:
        return post_request(uri=uri, body=body, private_key=private_key, key_id=key_id, content_type=content_type,
                            method=method, timeout=timeout, retries=retries)
    else:
        post_request.delay(uri=uri, body=body, private_key=private_key, key_id=key_id, content_type=content_type,
                           method=method, timeout=timeout, retries=retries)
        return True


def _retryable_status(status_code: int) -> bool:
    """A peer's answer worth sending again later: 429 Too Many Requests or any 5xx."""
    return status_code == 429 or status_code >= 500


# An inbox that answered a delivery with 410 Gone is remembered under this prefix and its URI, for good: only that
# inbox stops getting deliveries, not its instance (owner decision 2026-12-12). Kept in Redis, so losing it costs one
# more delivery, whose 410 marks the inbox again.
GONE_INBOX_PREFIX = 'gone-inbox:'


def mark_inbox_gone(uri: str) -> None:
    """Remember that the inbox at `uri` answered 410 Gone. Best effort: a Redis failure is logged, never raised."""
    try:
        app_pkg.redis_client.set(GONE_INBOX_PREFIX + uri, 1)
    except Exception as e:
        current_app.logger.warning(f'Could not record gone inbox {uri}: {e}')


def inbox_gone(uri: str) -> bool:
    """True when the inbox at `uri` has answered 410 Gone. A Redis failure reads as not gone, so it delivers."""
    try:
        return bool(app_pkg.redis_client.exists(GONE_INBOX_PREFIX + uri))
    except Exception as e:
        current_app.logger.warning(f'Could not read gone inbox {uri}: {e}')
        return False


def publish_async_posts(signed: list) -> None:
    """Hand `signed` deliveries, each HttpSignature.signed_request(..., send_via_async=True)'s (url, headers, body)
    for one activity, to the piefed_notifs service over Redis, which POSTs them without retry. A delivery to one of
    our own domains is left out after an INFO line, as post_request refuses one (plan C4); nothing is published when
    none is left. Nor is anything when the activity's actor is not on a domain of ours, as post_request refuses it."""
    if signed:
        body = json.loads(signed[0][2])   # one activity, the same body for every inbox
        if isinstance(body, dict) and 'actor' in body and not is_hosted_uri(_actor_id(body['actor'])):
            current_app.logger.warning(f"actor not on a domain of ours, not sent: {body.get('id')}")
            return
    deliveries = []
    for delivery in signed:
        if is_hosted_uri(delivery[0]):
            current_app.logger.info(f'hosted domain, not sent: {delivery[0]}')
        elif inbox_gone(delivery[0]):
            current_app.logger.info(f'inbox gone (410), not sent: {delivery[0]}')
        else:
            deliveries.append(delivery)
    if deliveries:
        app_pkg.redis_client.publish("http_posts:activity", json.dumps({'urls': [url for url, _, _ in deliveries],
                                                                        'headers': [h for _, h, _ in deliveries],
                                                                        'data': deliveries[0][2].decode('utf-8')}))


def _actor_id(actor) -> str | None:
    """The id an activity's `actor` names: the URL itself, or an embedded actor's `id`; None for anything else."""
    if isinstance(actor, dict):
        actor = actor.get('id')
    return actor if isinstance(actor, str) else None


@celery.task
def post_request(uri: str, body: dict | None, private_key: str, key_id: str,
                 content_type: str = "application/activity+json",
                 method: Literal["get", "post"] = "post", timeout: int = 10, retries: int = 0):
    session = get_task_session()
    try:
        if refused_outbound(body, uri, session):   # nothing local-only leaves, nor a queued retry of it
            return
        if is_hosted_uri(uri):
            # One of our own domains (plan C4): its activity was stored directly, so it is never posted to ourselves
            # over the network, nor is a queued retry of it
            session.add(ActivityPubLog(direction='out', result='failure',
                                       activity_type=body.get('type', '') if isinstance(body, dict) else '',
                                       activity_id=body.get('id') if isinstance(body, dict) else None,
                                       activity_json=json.dumps(body),
                                       exception_message=f'hosted domain, not sent: {uri}'))
            session.commit()
            return
        if not isinstance(body, dict) or not body.get('id'):
            # Nothing a peer could accept: log it as a failure rather than raise with no log row (D768)
            session.add(ActivityPubLog(direction='out', activity_type='', result='failure',
                                       activity_json=json.dumps(body),
                                       exception_message=f'no activity id, not sent: {uri}'))
            session.commit()
            return
        if 'actor' in body and not is_hosted_uri(_actor_id(body['actor'])):
            # A peer checks that an activity's id and its actor share a domain, so one whose actor is not ours (an
            # account stored under another base address, a malformed actor) is refused by every peer and names a
            # host we never federate as: it fails here, once, logged, instead of at each inbox
            session.add(ActivityPubLog(direction='out', result='failure', activity_type=body.get('type', ''),
                                       activity_id=body['id'], activity_json=json.dumps(body),
                                       exception_message=f'actor not on a domain of ours, not sent: {uri}'))
            session.commit()
            return
        if uri and inbox_gone(uri):   # the inbox answered 410 Gone before: nothing more goes to it
            session.add(ActivityPubLog(direction='out', result='failure', activity_type=body.get('type', ''),
                                       activity_id=body['id'], activity_json=json.dumps(body),
                                       exception_message=f'inbox gone (410), not sent: {uri}'))
            session.commit()
            return
        if '@context' not in body:  # add a default json-ld context if necessary
            body['@context'] = default_context()
        type = body['type'] if 'type' in body else ''
        log = ActivityPubLog(direction='out', activity_type=type, result='processing', activity_id=body['id'], exception_message='')
        log.activity_json = json.dumps(body)
        session.add(log)

        http_status_code = None
        transport_failure = False

        if uri is None or uri == '':
            log.result = 'failure'
            log.exception_message = 'empty uri'
        else:
            try:
                result = double_knock(uri, lambda signature_format: HttpSignature.signed_request(
                    uri, body, private_key, key_id, content_type, method, timeout, signature_format=signature_format))
                http_status_code = result.status_code
                record_delivery(uri, str(result.status_code), result.text)   # the outbound delivery alert's count
                if not 200 <= result.status_code < 300:   # every 2xx is a success (RFC 9110 section 15.3)
                    log.result = 'failure'
                    log.exception_message = f'{result.status_code}: {result.text:.100}' + ' - '
                    if 'DOCTYPE html' in result.text:
                        # An HTML page instead of a JSON answer (2024: flaky instances): logged without its markup.
                        # The status decides what happens next, not the body (RFC 9110 section 15.6): a 5xx or 429
                        # page, which a proxy in front of a briefly down peer almost always serves, is retried like
                        # any other; only a page answering with another code is ignored.
                        log.exception_message = f'{result.status_code}: HTML instead of JSON response - '
                        if not _retryable_status(result.status_code):
                            log.result = 'ignored'
                    elif 'community_has_no_followers' in result.text:
                        fix_local_community_membership(uri, private_key, session)
                    elif result.status_code == 400 and 'person_is_banned_from_site' in result.text:
                        # D1379. The trigger is a SUBSTRING of the peer's body, so
                        # the body need not be JSON at all -- an HTML error page
                        # carrying that phrase reached `.json()` and raised. The
                        # raise was caught below, but `result.close()` is after this
                        # branch, so the response leaked each time a peer chose to
                        # answer this way.
                        try:
                            banned_json = result.json()
                        except Exception:
                            banned_json = None
                        if banned_json is not None:
                            process_banned_message(banned_json, furl(uri).host, session)
                    elif result.status_code == 410:
                        # Gone is the inbox's answer about itself (RFC 9110 section 15.5.11), not the instance's:
                        # only that inbox gets nothing more, and only what is queued for it is dropped (owner
                        # decision 2026-12-12). A PieFed instance closed for good answers 410 at its shared inbox,
                        # so every delivery to it stops this way too.
                        mark_inbox_gone(uri)
                        session.query(SendQueue).filter_by(destination=uri).delete()
                    elif result.status_code == 418:    # an instance refusing us for good: never send to it again
                        existing_instance = session.query(Instance).filter_by(domain=furl(uri).host).first()
                        if existing_instance:
                            existing_instance.gone_forever = True
                        session.query(SendQueue).filter_by(destination_domain=furl(uri).host).delete()
                    else:
                        if current_app.debug:
                            current_app.logger.error(f'Response code for post attempt to {uri} was ' +
                                                     str(result.status_code) + ' ' + result.text[:50])
                log.exception_message += uri
                if result.status_code != 200 and 200 <= result.status_code < 300:
                    log.exception_message += f' {result.status_code}'
                result.close()
            except Exception as e:
                log.result = 'failure'
                log.exception_message = 'could not send:' + str(e)
                if current_app.debug:
                    current_app.logger.error(f'Exception while sending post to {uri}')
                http_status_code = 404
                # couldn't connect, DNS, timeout etc - signed_request re-raises all of these as httpx.HTTPError. Not a
                # request httpx refused to send (RequestNotSendable): a retry would be refused the same way.
                transport_failure = isinstance(e, httpx.HTTPError) and not isinstance(e, RequestNotSendable)
                if not isinstance(e, RequestNotSendable):   # one we refused to send asked no peer anything
                    record_delivery(uri, 'timeout' if isinstance(e, httpx.TimeoutException) else 'error', str(e))
        if log.result == 'processing':
            log.result = 'success'
        session.commit()

        if log.result != 'failure':
            return
        else:
            if not transport_failure:   # transport failures report 404 internally; only a peer's answer counts
                record_delivery_refusal(session, body, http_status_code)
                record_relay_refusal(session, body, http_status_code)
            if transport_failure or (http_status_code is not None and _retryable_status(http_status_code)):
                if content_type == "application/activity+json":
                    # Calculate retry delay with exponential backoff. 1 min, 2 mins, 4 mins, 8 mins, up to 4h
                    backoff = 60 * (2 ** retries)
                    backoff = min(backoff, 15360)
                    session.add(SendQueue(destination=uri, destination_domain=furl(uri).host, actor=key_id,
                                             private_key=private_key, payload=json.dumps(body), retries=retries,
                                             retry_reason=log.exception_message,
                                             send_after=utcnow() + timedelta(seconds=backoff)))
                    session.commit()

            return
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def process_banned_message(banned_json, instance_domain: str, session):
    """Record that a peer has told us one of our users is banned from it.

    Reached from post_request when a delivery of ours comes back
    `400` with `person_is_banned_from_site` in the body. Both the status and the
    body are the peer's choice, so everything here is untrusted input.

    D1379. `banned_json['message']` was read by hand: absent was `KeyError` and a
    non-string was `AttributeError: ... has no attribute 'strip'` from inside
    `find_actor_or_create`. The caller catches both -- into a logged failure --
    but its `result.close()` sits after this branch, so a raise here leaked the
    HTTP response, on every delivery to a peer that chose to answer this way.
    D1372's family at a fifth site.
    """
    actor = _as_text(banned_json.get('message') if isinstance(banned_json, dict)
                     else None)
    if actor is None:
        return
    # only one stored here: the message is the peer's, so nothing is fetched or created for it
    if validate_remote_actor(actor.strip()) and (banned_person := find_actor_by_url(actor.strip())):
        instance = session.query(Instance).filter(Instance.domain == instance_domain.lower()).first()
        if instance:
            session.execute(text(
                '''
                INSERT INTO "instance_ban" (user_id, instance_id, banned_until)
                VALUES (:user_id, :instance_id, :banned_until)
                ON CONFLICT (user_id, instance_id)
                DO UPDATE SET banned_until = EXCLUDED.banned_until
                WHERE instance_ban.auto_ban IS NOT TRUE
                '''
            ), {
                "user_id": banned_person.id,
                "instance_id": instance.id,
                "banned_until": utcnow() + timedelta(days=1)
            })
            session.commit()


def signed_get_request(uri: str, private_key: str, key_id: str, content_type: str = "application/activity+json",
                       method: Literal["get", "post"] = "get", timeout: int = 10, ) -> httpx.Response:
    """A GET of `uri` signed as `key_id`, in the format double_knock picks (the other once on a 401). Each attempt
    is signed only, then fetched through _capped_get like get_request: at most FETCH_MAX_BYTES of body within
    FETCH_MAX_SECONDS (else ResponseTooLarge), no redirects, `timeout` per read, no sleep and no retry. It used to
    read through HttpSignature.signed_request's own uncapped GET, so a hostile origin could pin a worker with a huge
    or slow body. `content_type` and `method` are IGNORED, kept only so the six callers' signature still holds:
    a GET has no body for content_type to describe, and the request is always signed and sent as a GET, since every
    caller asks for one and _capped_get only GETs. Raises ValueError for a URI the signer refuses, httpx.HTTPError
    on transport failure."""
    if is_hosted_uri(uri):   # one of our own domains (plan C4): never fetched over HTTP; a non-200 like any miss
        current_app.logger.info(f'hosted domain, not fetched: {uri}')
        return httpx.Response(HOSTED_FETCH_STATUS)

    def send(signature_format: str) -> httpx.Response:
        # send_via_async: sign only; the GET itself goes through _capped_get's cap and deadline
        _uri, headers, _body = HttpSignature.signed_request(uri, None, private_key, key_id, content_type, method='get',
                                                            timeout=timeout, send_via_async=True,
                                                            signature_format=signature_format)
        return _capped_get(uri, headers=headers, timeout=timeout)

    return double_knock(uri, send)


def signed_get_capped(uri: str, private_key: str, key_id: str, max_bytes: int,
                      max_seconds: float = 15) -> tuple[int, bytes | None]:
    """A GET of `uri` signed as `key_id`, sent through get_request_capped: its SSRF guards, no redirects, at most
    max_bytes of body and a wall-clock deadline of max_seconds per attempt. Returns (status, body) as
    get_request_capped does (body None when over the cap or late; max_bytes=0 reads the status only).

    signed_get_request is capped too (_capped_get, an httpx.Response or ResponseTooLarge); this is the variant for
    callers that want (status, body) and a cap of their own, with an over-cap or late body as None rather than an
    exception. The signature format alternates as in double_knock: the format the instance is known to accept first,
    the other exactly once on a 401 (remembered on a 2xx) -- at most two signed requests, so at most
    2 * max_seconds. Raises httpx.HTTPError on transport failure."""
    if is_hosted_uri(uri):   # one of our own domains (plan C4): never fetched over HTTP
        current_app.logger.info(f'hosted domain, not fetched: {uri}')
        return HOSTED_FETCH_STATUS, None
    domain = host_of(uri)

    def send(signature_format: str) -> tuple[int, bytes | None]:
        # send_via_async: sign only; the GET itself goes through get_request_capped's cap and deadline
        _uri, headers, _body = HttpSignature.signed_request(uri, None, private_key, key_id, method='get',
                                                            send_via_async=True, signature_format=signature_format)
        return get_request_capped(uri, max_bytes, headers=headers, max_seconds=max_seconds)

    signature_format = _instance_signature_format(domain)
    status, body = send(signature_format)
    if status != 401:
        return status, body
    alternate = _other_signature_format(signature_format)
    status, body = send(alternate)
    if 200 <= status < 300:
        _remember_signature_format(domain, alternate)
    return status, body


# pyld's default loader fetches every @context over the network, uncached and
# with no timeout, at a URL the sender chose; serve bundled copies instead.
jsonld.set_document_loader(ld_document_loader)


def parse_signature_header(signature: str | None) -> dict[str, str]:
    """The Signature header's parts, keyed by lowercased name -- the one parser for it (D768), read by
    parse_signature for verification and by signature_part for the (created)/(expires) pseudo-headers."""
    parts = {}
    for part in (signature or '').split(','):
        # maxsplit=1, or a base64 value loses its padding and a keyId loses its
        # query string
        name, equals, value = part.partition('=')
        if not equals:
            continue
        parts[name.strip().lower()] = value.strip().strip('"')
    return parts


# Get a piece of the signature string, '' when it is absent
def signature_part(signature, key):
    return parse_signature_header(signature).get(key, '')


# The headers an inbound signature must cover (S2.1). A POST without a signed digest lets the body be swapped;
# without (request-target) or host a signature can be replayed against another endpoint or instance.
POST_REQUIRED = frozenset({'(request-target)', 'host', 'date', 'digest'})
GET_REQUIRED = frozenset({'(request-target)', 'host', 'date'})


def _check_required(signed: set[str], required: frozenset[str], key_id: str | None, enforce: bool = False) -> None:
    """Refuse (or, with SIG_REQUIRED_HEADERS_ENFORCE off and `enforce` False, log) a valid signature that leaves a
    required header uncovered."""
    missing = required - signed
    if not missing:
        return
    names = ' '.join(sorted(missing))
    if enforce or current_app.config.get('SIG_REQUIRED_HEADERS_ENFORCE'):
        raise VerificationError(f'unsigned required header: {names}')
    current_app.logger.warning(f'Signature from {host_of(key_id or "")} does not sign: {names}')


# The RFC 9421 components that stand in for each cavage header a signature must cover. "date" has none: an RFC 9421
# signature's `created` parameter is checked at verification instead.
CAVAGE_TO_RFC9421 = {'(request-target)': {'@method', '@target-uri'}, 'host': {'@target-uri'}, 'date': set(),
                     'digest': {'content-digest'}}


def _rfc9421_required(required: frozenset[str]) -> frozenset[str]:
    return frozenset().union(*(CAVAGE_TO_RFC9421[name] for name in required))


def raw_request_target(request, with_query: bool = True) -> str:
    """The request's path, and query when it has one and `with_query`, exactly as the client sent them: a signer
    signs the target as it goes on the wire, percent-encoding and all (draft-cavage section 2.3, RFC 9421 @path),
    and `request.path` is PATH_INFO, which WSGI has already percent-decoded. The WSGI server's RAW_URI (gunicorn,
    Werkzeug) or REQUEST_URI carries the raw form; without either the decoded path is all there is."""
    raw = request.environ.get('RAW_URI') or request.environ.get('REQUEST_URI')
    if raw:
        if not raw.startswith('/'):   # absolute-form (RFC 9112 section 3.2.2): only its path and query
            parts = urlsplit(raw)
            raw = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
        path, _, query = raw.partition('?')
    else:
        path, query = request.path, request.query_string.decode('latin-1')
    return f'{path}?{query}' if with_query and query else path


def _target_uri(request) -> str:
    """The URI an RFC 9421 signer must have signed: SERVER_URL's scheme and authority (https in HTTP_PROTOCOL
    'mixed'), then the path and query. Never the Host header as sent (R-HOSTPIN): a signature made for another
    instance, replayed here with that instance's Host, must not verify.

    A request addressed to another federating domain of ours (each is an ActivityPub server of its own, plan C3)
    was signed for that domain, so its target is that domain's own scheme and authority. Only a federating domain
    can be named this way: any other Host, a local-only domain's (the onion) among them, is answered by SERVER_URL
    as before, so a signature made for it does not verify."""
    path = raw_request_target(request)
    storefront = domain_for_host(request.host)
    if storefront is not None and storefront.federates and not storefront.is_primary:
        return f"{domain_base_url(storefront)}{path}"
    server = urlparse(current_app.config['SERVER_URL'])
    return f"{server.scheme}://{server.netloc}{path}"


def _authority(value: str) -> str:
    """A Host value compared as an authority: lowercased, a default port (:443, :80) dropped."""
    value = value.strip().lower()
    for port in (':443', ':80'):
        if value.endswith(port):
            return value[:-len(port)]
    return value


def _check_signed_host(request) -> None:
    """Refuse a cavage signature whose signed Host is not this instance (R-HOSTPIN): otherwise a request signed
    for another instance verifies here when replayed with that instance's Host. Every federating domain is an
    ActivityPub server of ours (plan C3), so a peer that signed for the one it posted to verifies; a local-only
    domain (the onion) is no server any peer may address, so a signature made for it does not. The primary domain is
    SERVER_NAME, port included: a stored domain is a bare host, so only SERVER_NAME can say which port a signed Host
    must carry."""
    host = _authority(request.headers.get('Host', ''))
    ours = {_authority(current_app.config['SERVER_NAME'])} | \
        {row.domain for row in domain_rows() if row.federates and not row.is_primary}
    if host not in ours:
        raise VerificationError(f'Signed host {request.headers.get("Host", "")} is not this instance')


# Where HttpSignature.verify_request leaves the time a verified signature covers (signed_at)
SIGNED_AT_ENVIRON = 'piefed.signed_at'


def http_date_seconds(value) -> int | None:
    """An HTTP date in epoch seconds, or None when there is none or it does not parse."""
    try:
        dt = parse_http_date(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:   # a `-0000` Date parses naive: it is UTC, not the host's timezone
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def signed_at(request) -> int | None:
    """The time, in epoch seconds, that the request's verified HTTP signature covers: the Date header when a cavage
    signature signs `date`, the verifying label's `created` for RFC 9421. None when no verification passed, or the
    signature covers no time."""
    return request.environ.get(SIGNED_AT_ENVIRON)


def is_rfc9421(request) -> bool:
    """True when the request carries an RFC 9421 signature (Signature-Input), which then decides verification,
    freshness and the keyId; otherwise it is a cavage request."""
    return 'signature-input' in request.headers


# A signer whose signature fails gets at most one key refetch in this many seconds (S2.3)
KEY_REFETCH_SECONDS = 300


def request_key_id(request) -> str | None:
    """The keyId the request's signature names (RFC 9421 or cavage), or None. Every keyId read goes through here."""
    if is_rfc9421(request):
        return rfc9421.parse_key_id(request.headers)
    return parse_signature_header(request.headers.get('Signature')).get('keyid') or None


# The HTTP signature formats this instance can send (S5). A peer's preference is learned by double-knocking.
SIGNATURE_FORMATS = ('cavage', 'rfc9421')


def _other_signature_format(signature_format: str) -> str:
    return 'rfc9421' if signature_format == 'cavage' else 'cavage'


def _instance_signature_format(domain: str) -> str:
    session = get_task_session()
    try:
        stored = session.query(Instance.signature_format).filter_by(domain=domain).scalar()
    finally:
        session.close()
    return stored if stored in SIGNATURE_FORMATS else 'cavage'


def _remember_signature_format(domain: str, signature_format: str) -> None:
    session = get_task_session()
    try:
        session.query(Instance).filter_by(domain=domain).update({'signature_format': signature_format})
        session.commit()
    finally:
        session.close()


def double_knock(uri: str, send) -> httpx.Response:
    """Send in the signature format `uri`'s instance is known to accept; on a 401 try the other format exactly
    once, remembering it when that succeeds. `send(signature_format)` makes one signed request. The format is read
    and written in short sessions of their own, so no database connection is held across the HTTP request."""
    domain = host_of(uri)
    signature_format = _instance_signature_format(domain)
    response = send(signature_format)
    if response.status_code != 401:
        return response
    response.close()
    alternate = _other_signature_format(signature_format)
    response = send(alternate)
    if 200 <= response.status_code < 300:
        _remember_signature_format(domain, alternate)
    return response


def _fetch_actor_key(actor_url: str) -> str | None:
    """The PEM `actor_url` publishes now, fetched with a signed GET as the acting domain's instance actor: in an inbox
    request, the domain it was delivered to (`acting_domain`), so a refetch for a delivery to a sister domain is that
    domain's, never the primary domain's; None on any failure, no instance key among them. Only the key is taken: the daily
    profile refresh does the rest."""
    try:
        private_key, key_id = instance_actor_signing(acting_domain())
        response = signed_get_request(actor_url, private_key, key_id)
    except (MissingInstanceKey, httpx.HTTPError, ValueError):
        return None
    try:
        if response.status_code != 200:
            return None
        return public_key_pem(response.json())
    except ValueError:   # JSONDecodeError
        return None
    finally:
        response.close()


def verify_refreshing_key(request, stored_key, required: frozenset[str] = frozenset(), *, owner_url,
                          rate_key: str, fetch_key, store_key, enforce: bool = False) -> None:
    """Verify `request` against `stored_key`; on failure, refetch the signer's key once and verify again.

    The refetch happens only when the keyId names a key on `owner_url`'s host (an unauthenticated request must not
    make this instance fetch from a host of its choosing), `owner_url` is set (None for a local actor), and
    `rate_key` was not used in the last KEY_REFETCH_SECONDS, and the failure is one a new key could cure (no stored
    key, an unusable one, or a signature that does not verify under it: KeyRefetchable). `fetch_key()` returns the
    published PEM or None; `store_key(pem)` persists a new one. `enforce` refuses a signature that leaves a `required`
    header unsigned whatever SIG_REQUIRED_HEADERS_ENFORCE says (a GET's entitlement, as signed_requester_actor).
    Raises VerificationError when the request does not verify."""
    try:
        if not stored_key:
            raise KeyMismatchError('No public key is stored for the signer')
        HttpSignature.verify_request(request, stored_key, required, enforce=enforce)
        return
    except (ValueError, TypeError, UnsupportedAlgorithm):
        first_error = UnusableKeyError('The stored public key is not a usable PEM')
    except VerificationError as e:
        first_error = e
    if not isinstance(first_error, KeyRefetchable):
        raise first_error
    key_host = host_of(request_key_id(request) or '')
    if not owner_url or not key_host or key_host != host_of(owner_url):
        raise first_error
    if not app_pkg.redis_client.set(rate_key, 1, nx=True, ex=KEY_REFETCH_SECONDS):
        raise first_error
    fetched = fetch_key()
    if not fetched or fetched == stored_key:
        raise first_error
    store_key(fetched)
    try:
        HttpSignature.verify_request(request, fetched, required, enforce=enforce)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise VerificationError('The refetched public key is not a usable PEM')


def verify_with_key_refresh(request, actor, required: frozenset[str] = frozenset()) -> None:
    """verify_refreshing_key for a User, Community or Feed: its stored key, a signed refetch of its actor
    document, and the key stored back on the row. A local actor, and one whose instance is gone for good or not
    online, is never refetched."""
    def store(pem):
        actor.public_key = pem
        db.session.commit()

    instance = actor.instance if actor.instance_id else None
    refetchable = not actor.is_local() and not (instance is not None and not instance.online())
    verify_refreshing_key(request, actor.public_key, required,
                          owner_url=actor.ap_profile_id if refetchable else None,
                          rate_key=f'sig-refetch:{actor.ap_profile_id}',
                          fetch_key=lambda: _fetch_actor_key(actor.ap_profile_id), store_key=store)


def _host_header(uri_parts) -> str:
    """The Host header for a request to `uri_parts` (urlparse's): the target URI's authority (RFC 9110 section 7.2),
    lowercased, an IPv6 literal in brackets, and a port kept unless it is the scheme's default, as httpx would send
    it. A cavage signature signs this value, so it must be the one sent. ValueError for a port that is no number."""
    host = uri_parts.hostname or ''
    if ':' in host:
        host = f'[{host}]'
    port = uri_parts.port   # ValueError when out of range or not a number
    if port is not None and (uri_parts.scheme, port) not in (('https', 443), ('http', 80)):
        host = f'{host}:{port}'
    return host


class HttpSignature:
    """
    Allows for calculation and verification of HTTP signatures
    """

    # Class-level cache for deserialized private keys
    _private_key_cache = {}  # key: hash of private_key, value: RSAPrivateKey instance
    _public_key_cache = {}  # key: hash of public_key, value: RSAPublicKey instance
    _cache_max_size = 1000  # Limit to prevent unbounded growth

    @classmethod
    def _get_private_key_instance(cls, private_key: str) -> rsa.RSAPrivateKey:
        """
        Get a deserialized private key instance from cache, or load and cache it.
        Uses SHA-256 hash of the private key as the cache key to avoid storing large strings.
        """
        # Use hash of private key as cache key (shorter than full PEM string)
        key_hash = hashlib.sha256(private_key.encode()).hexdigest()

        if key_hash not in cls._private_key_cache:
            # Simple size limit: clear oldest half when full
            if len(cls._private_key_cache) >= cls._cache_max_size:
                # Remove first half
                keys_to_remove = list(cls._private_key_cache.keys())[:cls._cache_max_size // 2]
                for k in keys_to_remove:
                    del cls._private_key_cache[k]

            # Deserialize and cache
            cls._private_key_cache[key_hash] = cast(
                rsa.RSAPrivateKey,
                serialization.load_pem_private_key(
                    private_key.encode("ascii"),
                    password=None,
                ),
            )

        return cls._private_key_cache[key_hash]

    @classmethod
    def _get_public_key_instance(cls, public_key: str) -> rsa.RSAPublicKey:
        """
        Get a deserialized public key instance from cache, or load and cache it.
        Uses SHA-256 hash of the public key as the cache key to avoid storing large strings.
        """
        # Use hash of public key as cache key (shorter than full PEM string)
        key_hash = hashlib.sha256(public_key.encode()).hexdigest()

        if key_hash not in cls._public_key_cache:
            # Simple size limit: clear oldest half when full
            if len(cls._public_key_cache) >= cls._cache_max_size:
                # Remove first half
                keys_to_remove = list(cls._public_key_cache.keys())[:cls._cache_max_size // 2]
                for k in keys_to_remove:
                    del cls._public_key_cache[k]

            # Deserialize and cache
            cls._public_key_cache[key_hash] = cast(
                rsa.RSAPublicKey,
                serialization.load_pem_public_key(public_key.encode("ascii")),
            )

        return cls._public_key_cache[key_hash]

    @classmethod
    def calculate_digest(cls, data, algorithm="sha-256") -> str:
        """
        Calculates the digest header value for a given HTTP body
        """
        if algorithm == "sha-256":
            digest = hashes.Hash(hashes.SHA256())
            digest.update(data)
            return "SHA-256=" + base64.b64encode(digest.finalize()).decode("ascii")
        else:
            raise ValueError(f"Unknown digest algorithm {algorithm}")

    @classmethod
    def headers_from_request(cls, request: Request, header_names: list[str], with_query: bool = True) -> str:
        """
        Creates the to-be-signed header payload from a Flask request. (request-target) is '<method> <path>?<query>'
        when the request has a query (draft-cavage section 2.3); `with_query=False` builds the legacy path-only form.
        The target is the raw one the client sent (raw_request_target). A header the signature lists but the request
        does not carry, or a listed (created)/(expires) with no such signature parameter, is a VerificationFormatError
        (draft-cavage section 2.3, step 2): it never signs as an empty value.
        """
        headers = {}
        for header_name in header_names:
            if header_name == "(request-target)":
                value = f"{request.method.lower()} {raw_request_target(request, with_query)}"
            elif header_name in ('(created)', '(expires)'):
                value = signature_part(request.headers.get('Signature'), header_name[1:-1])
                if not value:
                    raise VerificationFormatError(f'Signature lists {header_name} but has no {header_name[1:-1]}')
            else:
                value = request.headers.get(header_name)
                if value is None:
                    raise VerificationFormatError(f'Signed header {header_name} is not in the request')
            headers[header_name] = value
        return "\n".join(f"{name.lower()}: {value}" for name, value in headers.items())

    @classmethod
    def parse_signature(cls, signature: str) -> "HttpSignatureDetails":
        """The Signature header's details. `algorithm` is optional, '' when absent (draft-cavage-12 section 2.1.3:
        the key's own metadata decides); `headers` is optional too, and absent means `(created)` alone (section
        2.1.6). keyId and signature are required; a `headers` that lists nothing is a format error."""
        bits = parse_signature_header(signature)
        try:
            signature_details: HttpSignatureDetails = {
                "headers": bits.get("headers", "(created)").split(),
                "signature": base64.b64decode(bits["signature"]),
                "algorithm": bits.get("algorithm", ""),
                "keyid": bits["keyid"],
            }
        except KeyError as e:
            key_names = " ".join(bits.keys())
            raise VerificationError(
                f"Missing item from details (have: {key_names}, error: {e})"
            )
        except ValueError:   # binascii.Error for bad padding, a plain ValueError for non-ASCII
            raise VerificationFormatError("Signature is not valid base64")
        if not signature_details["headers"]:
            raise VerificationFormatError("Signature headers list nothing")
        return signature_details

    @classmethod
    def compile_signature(cls, details: "HttpSignatureDetails") -> str:
        value = f'keyId="{details["keyid"]}",headers="'
        value += " ".join(h.lower() for h in details["headers"])
        value += '",signature="'
        value += base64.b64encode(details["signature"]).decode("ascii")
        value += f'",algorithm="{details["algorithm"]}"'
        return value

    @classmethod
    def verify_signature(
            cls,
            signature: bytes,
            cleartext: str,
            public_key: str,
            algorithm: str = "rsa-sha256",
    ):
        """Verify `signature` over `cleartext` with `public_key`. rsa-sha256 is RSASSA-PKCS1-v1_5 with SHA-256. hs2019,
        or no algorithm at all, takes the scheme from the key (draft-cavage-12 section 2.1.3): an RSA key is tried
        as PKCS#1 v1.5/SHA-256 first, which is what fediverse servers sign under hs2019, then as RSASSA-PSS/SHA-512,
        the scheme the draft names for it; an Ed25519 key as Ed25519. These are the RFC 9421 verifier's own rules."""
        public_key_instance = cls._get_public_key_instance(public_key)
        try:
            data = cleartext.encode("ascii")
        except UnicodeEncodeError:
            # Werkzeug reads header values as latin-1, so a peer can send one no ASCII cleartext holds
            raise VerificationFormatError("Signed headers are not ASCII")
        rfc9421.verify_signature_bytes(public_key_instance, 'rsa-v1_5-sha256' if algorithm == 'rsa-sha256' else None,
                                       signature, data)

    @classmethod
    def precheck(cls, request: Request, *, now: float | None = None):
        """
        Checks digest and freshness before signature verification.
        Digest or Content-Digest is required, and each present must match the body. A cavage request's Date must
        be within 1 hour; an RFC 9421 request needs no Date, its created time must be in rfc9421's window instead.
        `now` (epoch seconds) stands in for the clock.
        """
        has_digest = "digest" in request.headers
        has_content_digest = "content-digest" in request.headers
        if not has_digest and not has_content_digest:
            raise VerificationFormatError("No digest header present")
        if has_digest:
            cls.check_digest(request.headers["digest"], request.data)
        if has_content_digest:
            rfc9421.check_content_digest(request.headers, request.data)

        if is_rfc9421(request):
            rfc9421.check_fresh(request.headers, now=None if now is None else int(now))
        else:
            cls.check_date(request, now=now)

    @classmethod
    def check_digest(cls, value: str, body: bytes) -> None:
        """Raise unless every supported instance-digest in the Digest header `value` matches `body` (RFC 3230): a
        comma-separated list of `algorithm=base64`, algorithm names in any case (section 4.1.1). SHA-256 and SHA-512
        (RFC 5843) are checked, others ignored; a header with neither is a format error, like Content-Digest's."""
        checked = False
        for instance_digest in value.split(','):
            algorithm, _, encoded = instance_digest.strip().partition('=')
            hasher = rfc9421.DIGESTS.get(algorithm.strip().lower())
            if hasher is None:
                continue
            try:
                expected = base64.b64decode(encoded.strip(), validate=True)
            except ValueError:   # binascii.Error
                raise VerificationFormatError("Digest is incorrect")
            if expected != hasher(body).digest():
                raise VerificationFormatError("Digest is incorrect")
            checked = True
        if not checked:
            raise VerificationFormatError("Digest has no supported algorithm")

    @classmethod
    def check_date(cls, request: Request, *, now: float | None = None):
        """
        The Date header must be present, a valid HTTP date and within 1 hour of now (`now`, epoch seconds, stands in
        for the clock). Without this a captured signed request could be replayed forever. Any of RFC 9110 section
        5.6.7's three forms is read: IMF-fixdate, and the obsolete rfc850 and asctime forms recipients must accept.
        """
        if "date" not in request.headers:
            raise VerificationFormatError("No date header present")
        try:
            header_date = parse_http_date(request.headers["date"])
        except (TypeError, ValueError):
            # a peer's malformed date is the caller's 400, not a traceback
            raise VerificationFormatError("Date is not a valid HTTP date")
        if header_date.tzinfo is None:
            # asctime, the one HTTP-date form with no zone, is GMT (RFC 9110 section 5.6.7); so is `-0000`. A zoneless
            # date in another form is none of the three, and is read as GMT too, as harmless leniency.
            header_date = header_date.replace(tzinfo=timezone.utc)
        current = time.time() if now is None else now
        if abs(current - header_date.timestamp()) > 3600:
            raise VerificationFormatError("Date is too far away")

    @classmethod
    def check_signature_times(cls, parameters: dict[str, str], *, now: int | None = None) -> None:
        """Refuse a cavage signature whose `created` is in the future or whose `expires` has passed (draft-cavage-12
        sections 2.1.4, 2.1.5), checked whenever the parameter is present, signed or not. The windows are the ones
        this module already applies to signature times: a `created` may run CREATED_MAX_SKEW_SECONDS ahead and be
        at most CREATED_MAX_AGE_SECONDS old, as an RFC 9421 `created` (the age is the Date window too), and an
        `expires` may have passed by LD_SIGNATURE_EXPIRY_SKEW, as an LD signature's (both skews are 5 minutes).
        A value that is not an integer is a format error. `now` (epoch seconds) stands in for the clock."""
        current = int(time.time()) if now is None else now
        times = {}
        for name in ('created', 'expires'):
            if name in parameters:
                try:
                    times[name] = int(parameters[name])
                except ValueError:
                    raise VerificationFormatError(f'Signature {name} is not an integer')
        if 'created' in times:
            if times['created'] > current + rfc9421.CREATED_MAX_SKEW_SECONDS:
                raise VerificationError('Signature is from the future')
            if times['created'] < current - rfc9421.CREATED_MAX_AGE_SECONDS:
                raise VerificationError('Signature is too old')
        if 'expires' in times and times['expires'] + LD_SIGNATURE_EXPIRY_SKEW.total_seconds() < current:
            raise VerificationError('Signature has expired')

    @classmethod
    def verify_request(cls, request: Request, public_key, required: frozenset[str] = frozenset(), *,
                       enforce: bool = False, now: int | None = None):
        """
        Verifies that the request has a valid signature for its body, and that the signature covers every
        header in `required` (see _check_required; `enforce` refuses a gap whatever SIG_REQUIRED_HEADERS_ENFORCE
        says). An RFC 9421 request (see is_rfc9421) is verified as one, its created time checked, and only a
        label naming the keyId request_key_id reads (the one the caller resolved `public_key` from) can verify.
        A cavage signature's `created` and `expires` are checked against the clock (check_signature_times).
        `now` (epoch seconds) stands in for the clock.
        """
        if is_rfc9421(request):
            key_id = request_key_id(request)
            if key_id is None:
                raise VerificationFormatError("Signature-Input names no keyid")
            covered = rfc9421.verify(request.method, _target_uri(request), request.headers, request.get_data(),
                                     public_key, key_id=key_id, now=now)
            _check_required(set(rfc9421.normalise_covered(covered)), _rfc9421_required(required), key_id, enforce)
            request.environ[SIGNED_AT_ENVIRON] = covered.created
            return True

        # Get the signature details
        if "signature" not in request.headers:
            raise VerificationFormatError("No signature header present")
        signature_details = cls.parse_signature(request.headers["signature"])

        # Reject unknown algorithms
        # hs2019 is used by some libraries to obfuscate the real algorithm per the spec
        # https://datatracker.ietf.org/doc/html/draft-cavage-http-signatures-12
        # An absent algorithm ('') is the key's own, as hs2019 is (draft-cavage-12 section 2.1.3)
        algorithm = signature_details["algorithm"]
        if algorithm not in ("rsa-sha256", "hs2019", ""):
            raise VerificationFormatError("Unknown signature algorithm")
        signed = {name.lower() for name in signature_details["headers"]}
        if algorithm == "rsa-sha256" and signed & {"(created)", "(expires)"}:
            # draft-cavage-12 section 2.3: (created) and (expires) with an rsa-* algorithm MUST be an error
            raise VerificationFormatError("rsa-sha256 cannot sign (created) or (expires)")
        cls.check_signature_times(parse_signature_header(request.headers["signature"]), now=now)
        # Create the signature payload
        headers_string = cls.headers_from_request(request, signature_details["headers"])
        try:
            cls.verify_signature(signature_details["signature"], headers_string, public_key, algorithm)
        except VerificationError:
            # Earlier PieFed and Mastodon signed (request-target) without the query; Mastodon still accepts that
            # form, and so does this, so such a signature covers no more than it ever did
            if not request.query_string or "(request-target)" not in signed:
                raise
            cls.verify_signature(signature_details["signature"],
                                 cls.headers_from_request(request, signature_details["headers"], with_query=False),
                                 public_key, algorithm)
        if "host" in signed:
            _check_signed_host(request)
        _check_required(signed, required, signature_details["keyid"], enforce)
        if "date" in signed:   # an uncovered Date is the sender's say-so: no signed time
            request.environ[SIGNED_AT_ENVIRON] = http_date_seconds(request.headers.get("date"))
        return True

    @classmethod
    def signed_request(
            cls,
            uri: str,
            body: dict | None,
            private_key: str,
            key_id: str,
            content_type: str = "application/activity+json",
            method: Literal["get", "post"] = "post",
            timeout: int = 5,
            send_via_async=False,
            signature_format: str = 'cavage'
    ):
        """
        Performs a request to the given path, with a document, signed
        as an identity.
        """
        if "://" not in uri:
            raise ValueError("URI does not contain a scheme")
        if is_invalid_get_request_uri(uri):
            raise ValueError("URI is invalid")
        if signature_format not in SIGNATURE_FORMATS:
            raise ValueError(f"Unknown signature format {signature_format}")
        # Create the core header field set
        uri_parts = urlparse(uri)
        date_string = http_date()
        target = f"{uri_parts.path}?{uri_parts.query}" if uri_parts.query else uri_parts.path   # draft-cavage 2.3
        headers = {
            "(request-target)": f"{method.lower()} {target}",   # the method lowercased (draft-cavage 2.3)
            "Host": _host_header(uri_parts),
            "Date": date_string,
        }
        # If we have a body, add a digest and content type
        if body is not None:
            if '@context' not in body:  # add a default json-ld context if necessary
                body['@context'] = default_context()
            body_bytes = json.dumps(body).encode("utf8")
            if signature_format == 'cavage':  # RFC 9421 sends Content-Digest instead (P5)
                headers["Digest"] = cls.calculate_digest(body_bytes)
            headers["Content-Type"] = content_type
        else:
            body_bytes = b""
        # GET requests get implicit accept headers added. A cavage signature covers every header set here, so the
        # Accept sent is the Accept signed.
        if method == "get":
            headers["Accept"] = AP_FETCH_ACCEPT
        if signature_format == 'rfc9421':
            del headers["(request-target)"]
            # Sign the target URI exactly as it goes on the wire: httpx never sends a fragment
            headers.update(rfc9421.sign(method, uri_parts._replace(fragment='').geturl(),
                                        body_bytes if body is not None else None, private_key, key_id))
        else:
            # Sign the headers
            signed_string = "\n".join(
                f"{name.lower()}: {value}" for name, value in headers.items()
            )

            private_key_instance = cls._get_private_key_instance(private_key)

            # RSA signature generation
            signature = private_key_instance.sign(
                signed_string.encode("ascii"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            headers["Signature"] = cls.compile_signature(
                {
                    "keyid": key_id,
                    "headers": list(headers.keys()),
                    "signature": signature,
                    "algorithm": "rsa-sha256",
                }
            )
            # Send the request with all those headers except the pseudo one
            del headers["(request-target)"]

        # Named as the signer's domain, so the two never disagree; the primary domain's for a key that is no domain's
        headers["User-Agent"] = user_agent(federating_domain_of_url(key_id) or primary_domain())
        if send_via_async:  # 'async' sending involves passing the data through to the piefed_notifs service. See announce_activity_to_followers().
            return uri, headers, body_bytes
        else:
            try:
                # Through _capped_request: the answer is read under the 1 MiB cap and the fetch deadline. For a
                # POST the status is kept and an answer over either is dropped rather than raised -- the activity
                # was delivered, and raising would have post_request send it again. A GET gets ResponseTooLarge
                # instead, not an empty document to parse. It never follows a redirect, which
                # is what `follow_redirects=method == "GET"` here always meant: every caller passes "post" (or
                # "get") lowercase, and no caller sends a GET through this path any more -- signed GETs only sign
                # (send_via_async) and fetch through _capped_get.
                response = _capped_request(
                    method,
                    uri,
                    headers=headers,
                    # `content=`, not `data=`. httpx takes raw bytes through
                    # `content=` and has deprecated passing them as `data=`,
                    # which it keeps only for form encoding -- so every
                    # outbound federation request raised
                    # `DeprecationWarning: Use 'content=<...>' to upload raw
                    # bytes/text content.` and will stop working when httpx
                    # drops it. Measured identical on the wire: same body,
                    # same Content-Type, same Content-Length, which is what
                    # the HTTP signature over the digest requires.
                    content=body_bytes,
                    timeout=timeout,
                    keep_status=method.lower() != 'get',
                )
            except (RequestNotSendable, ResponseTooLarge) as ex:
                # Kept as their own type, as neither is worth a retry: httpx refused the request itself, which it
                # will do again (post_request logs it and does not queue it to be sent again), or a GET's answer was
                # over the cap or the deadline. Neither carries a request, so the url is the one asked for.
                raise type(ex)(f"HTTP Exception for {uri} - {ex}") from None
            except httpx.HTTPError as ex:
                # Convert to a more generic error we handle
                raise httpx.HTTPError(f"HTTP Exception for {ex.request.url} - {ex}") from None

            # D1322. There was a branch here raising ValueError for a 4xx POST.
            # It had never run: `method` is `Literal["get", "post"]` and every
            # caller passes it lowercase, so `method == "POST"` is always False.
            #
            # DO NOT "FIX" IT TO `method.lower() == "post"`. `post_request`
            # above is the caller, and it reads 4xx RESPONSES rather than
            # catching an exception: `community_has_no_followers` calls
            # `fix_local_community_membership`, `person_is_banned_from_site`
            # calls `process_banned_message`, 410 marks the inbox gone and 418
            # the instance, emptying their SendQueue. A raise here lands in that
            # function's `except Exception`, which records `http_status_code =
            # 404` and does none of them -- so waking this branch up would stop
            # this instance ever noticing that a peer is gone.
            return response


class HttpSignatureDetails(TypedDict):
    algorithm: str
    headers: list[str]
    signature: bytes
    keyid: str


LD_SIGNATURE_EXPIRY_SKEW = timedelta(minutes=5)   # clock difference allowed past a signature's `expires`
SEC_EXPIRATION = "https://w3id.org/security#expiration"
# The deepest nesting of lists and objects LDSignature.verify_signature will expand or normalize, in the document and
# in its signature section. URDNA2015 over nested blank nodes costs roughly the cube of the depth, and it runs before
# the signature is checked: a 300-deep signature section took 13 s and a 200-deep "object" chain 4 s. Real
# activities nest about 5 levels (an Announce of a Create of a Note with a tag list of objects), so 32 leaves room
# for any genuine one while capping the work an unsigned sender can cause at milliseconds.
LD_MAX_NESTING_DEPTH = 32


def json_nesting_depth(node) -> int:
    """How deeply `node` nests lists and objects: 0 for a scalar, 1 for a flat list or object. Iterative, as JSON
    can nest deeper than the interpreter's recursion limit."""
    deepest, pending = 0, [(node, 1)]
    while pending:
        node, level = pending.pop()
        children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else None
        if children is not None:
            deepest = max(deepest, level)
            pending.extend((child, level + 1) for child in children)
    return deepest


class LDSignature:
    """
    Creates and verifies signatures of JSON-LD documents
    """

    @classmethod
    def verify_signature(cls, document: dict, public_key: str) -> None:
        """
        Verifies a document. Raises VerificationError (VerificationFormatError for a malformed signature section
        or a document the signature does not cover) unless the signature is genuine and covers every key and
        value of the JSON pyfedi will read (see check_ld_coverage). On success the document is stripped, in place,
        of null values and empty lists, which the signature cannot cover. An LD signature authenticates only who
        sent what kind of activity about which object: the inbox hands an LD-accepted activity to
        process_inbox_request with ld_signed=True, which takes content from the origin instead.
        """
        # Strip out the signature from the incoming document
        signature = document.pop("signature", None)
        # Before any JSON-LD work, whose cost grows with the cube of the depth: too deep is treated as unsigned
        if max(json_nesting_depth(document), json_nesting_depth(signature)) > LD_MAX_NESTING_DEPTH:
            raise VerificationError(f"Nested deeper than {LD_MAX_NESTING_DEPTH} levels")
        if not isinstance(signature, dict) or not all(
                isinstance(signature.get(key), str) for key in ("type", "creator", "created", "signatureValue")):
            raise VerificationFormatError("Invalid signature section")
        if signature["type"].lower() != "rsasignature2017":
            raise VerificationFormatError("Unknown signature type")
        # Create the options document: like Mastodon, every key of the signature section except these three,
        # so an `expires` the signer included is hashed too
        options = {key: value for key, value in signature.items() if key not in ("type", "id", "signatureValue")}
        options["@context"] = "https://w3id.org/security/v1"
        # An expiry the signer set is honoured, so a relay cannot replay an old signed body; none is still accepted.
        # Read from the expanded options, not the `expires` key: every alias (`expiration`, ...) hashes the same
        try:
            expanded = jsonld.expand(options)
        # ValueError: pyld's own, for a relative context IRI. No RecursionError: the section is at most
        # LD_MAX_NESTING_DEPTH deep
        except (jsonld.JsonLdError, ValueError):
            raise VerificationFormatError("Invalid signature section")
        for node in expanded:
            for value in node.get(SEC_EXPIRATION, []):
                try:
                    expires = parser.isoparse(value["@value"])
                    if expires.tzinfo is not None:
                        expires = expires.astimezone(timezone.utc).replace(tzinfo=None)
                    expired = expires + LD_SIGNATURE_EXPIRY_SKEW < utcnow()
                except (KeyError, TypeError, ValueError, OverflowError):
                    # OverflowError: a time at the edge of the datetime range (hour 24 of 9999-12-31, year 1
                    # or 9999 moved to UTC, the skew added past 9999)
                    raise VerificationFormatError("Invalid signature expiry")
                if expired:
                    raise VerificationError("Signature expired")
        try:
            check_ld_coverage(document)
        except LDCoverageError as e:
            raise VerificationFormatError(f"Signature does not cover the document: {e}") from e
        try:
            signature_value = base64.b64decode(signature["signatureValue"], validate=True)
        except binascii.Error as e:
            raise VerificationFormatError("Invalid signatureValue") from e
        # Get the normalised hash of each document
        final_hash = cls.normalized_hash(options) + cls.normalized_hash(document)
        # Verify the signature
        try:
            public_key_instance = serialization.load_pem_public_key(public_key.encode("ascii"))
        except (AttributeError, ValueError, UnsupportedAlgorithm) as e:
            raise VerificationError("Unusable public key") from e
        if not isinstance(public_key_instance, rsa.RSAPublicKey):
            raise VerificationError("Unusable public key")
        try:
            public_key_instance.verify(
                signature_value,
                final_hash,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature:
            raise VerificationError("Signature mismatch")
        # What produced no triple was not signed: pyfedi must not read it (R-LDDOWNGRADE)
        strip_empty_values(document)

    @classmethod
    def create_signature(
            cls, document: dict, private_key: str, key_id: str
    ) -> dict[str, str]:
        """
        Creates the signature for a document
        """
        # Create the options document
        options: dict[str, str] = {
            "@context": "https://w3id.org/security/v1",
            "creator": key_id,
            "created": format_ld_date(utcnow()),
        }
        # Get the normalised hash of each document
        final_hash = cls.normalized_hash(options) + cls.normalized_hash(document)
        # Create the signature
        private_key_instance: rsa.RSAPrivateKey = cast(
            rsa.RSAPrivateKey,
            serialization.load_pem_private_key(
                private_key.encode("ascii"),
                password=None,
            ),
        )
        signature = base64.b64encode(
            private_key_instance.sign(
                final_hash,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        )
        # Add it to the options document along with other bits
        options["signatureValue"] = signature.decode("ascii")
        options["type"] = "RsaSignature2017"
        return options

    @classmethod
    def normalized_hash(cls, document) -> bytes:
        """
        Takes a JSON-LD document and create a hash of its URDNA2015 form,
        in the same way that Mastodon does internally.

        Reference: https://socialhub.activitypub.rocks/t/making-sense-of-rsasignature2017/347
        """
        try:
            norm_form = jsonld.normalize(
                document,
                {"algorithm": "URDNA2015", "format": "application/n-quads"},
            )
        except jsonld.JsonLdError as e:
            # pyld wraps the real reason several levels down
            cause = e
            while isinstance(cause.__cause__, jsonld.JsonLdError):
                cause = cause.__cause__
            raise VerificationFormatError(f"Could not normalize document: {cause.args[0]}") from e
        except RecursionError:
            # pyld recurses once per level of nesting, and JSON can nest past the interpreter's limit
            raise VerificationFormatError("Could not normalize document: nested too deeply") from None
        except ValueError as e:   # pyld raises a plain ValueError for a relative context IRI with no base
            raise VerificationFormatError(f"Could not normalize document: {e}") from None
        digest = hashes.Hash(hashes.SHA256())
        digest.update(norm_form.encode("utf8"))
        return digest.finalize().hex().encode("ascii")


def default_context():
    context = [
        "https://www.w3.org/ns/activitystreams",
        "https://w3id.org/security/v1",
    ]
    if current_app.config['FULL_AP_CONTEXT']:
        context.append(copy.deepcopy(PYFEDI_CONTEXT_TERMS))
    return context


def fix_local_community_membership(uri: str, private_key: str, session):
    community = session.query(Community).filter_by(private_key=private_key).first()
    parsed_url = urlparse(uri)
    instance_domain = parsed_url.netloc
    instance = session.query(Instance).filter_by(domain=instance_domain).first()

    if community and instance:
        followers = session.query(CommunityMember).filter_by(community_id=community.id). \
            join(User, User.id == CommunityMember.user_id). \
            filter(User.instance_id == instance.id)
        for f in followers:
            session.execute(
                text('DELETE FROM "community_member" WHERE user_id = :user_id AND community_id = :community_id'),
                {'user_id': f.user_id, 'community_id': community.id})
