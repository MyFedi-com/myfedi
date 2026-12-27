"""draft-cavage-http-signatures-12 conformance of app/activitypub/signature.py, outbound and inbound.

tests/test_activitypub_signature.py signs with HttpSignature.signed_request and verifies with verify_request, so a bug
both halves share would pass there. Here most signing strings are built independently, and the draft's own Appendix C
signatures are verified over the strings it prints.
"""
import base64
from email.utils import parsedate_to_datetime
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from flask import request

from app.activitypub.signature import HttpSignature, VerificationError, VerificationFormatError, _host_header, \
    _target_uri, raw_request_target
from tests.factories import a_keypair

pytestmark = pytest.mark.usefixtures('site')

KEY_ID = 'https://remote.example/u/bob#main-key'
BODY = b'{"type": "Create"}'
NOW = 1_800_000_000


def _pkcs1v15(private_key, data):
    """The signature fediverse servers send in practice."""
    return serialization.load_pem_private_key(private_key.encode('ascii'), password=None).sign(
        data, padding.PKCS1v15(), hashes.SHA256())


def _pss_sha512(private_key, data):
    """The signature draft-cavage-12's registry names for an RSA key under hs2019."""
    return serialization.load_pem_private_key(private_key.encode('ascii'), password=None).sign(
        data, padding.PSS(mgf=padding.MGF1(hashes.SHA512()), salt_length=64), hashes.SHA512())


def _signed_context(app, sign, private_key, names, lines, *, algorithm='hs2019', params='', path='/inbox',
                    headers=None, environ=None):
    """A POST request context whose Signature covers `lines`, the signing string's lines, which the caller writes
    itself. `names` is the headers parameter; None for it or for `algorithm` leaves that parameter out.
    """
    signature = base64.b64encode(sign(private_key, '\n'.join(lines).encode('ascii'))).decode('ascii')
    parts = [f'keyId="{KEY_ID}"']
    if algorithm is not None:
        parts.append(f'algorithm="{algorithm}"')
    if params:
        parts.append(params)
    if names is not None:
        parts.append(f'headers="{" ".join(names)}"')
    parts.append(f'signature="{signature}"')
    sent = {'Host': 'test.piefed.local', 'Digest': HttpSignature.calculate_digest(BODY),
            'Content-Type': 'application/activity+json', 'Signature': ','.join(parts)}
    sent.update(headers or {})
    return app.test_request_context(path, method='POST', data=BODY, headers=sent, environ_overrides=environ or {})


def _standard_lines(path='/inbox'):
    """The signing string's lines for STANDARD."""
    return [f'(request-target): post {path}', 'host: test.piefed.local',
            f'digest: {HttpSignature.calculate_digest(BODY)}']


STANDARD = ['(request-target)', 'host', 'digest']


@pytest.mark.parametrize('algorithm', ['hs2019', None], ids=['hs2019', 'algorithm absent'])
def test_an_rsassa_pss_sha512_signature_verifies_under_hs2019(app, algorithm):
    """Section 2.1.3 takes hs2019's scheme from the key, and the registry names RSASSA-PSS with SHA-512 for an RSA key.
    An absent algorithm is read the same way.
    """
    private_key, public_key = a_keypair()
    with _signed_context(app, _pss_sha512, private_key, STANDARD, _standard_lines(), algorithm=algorithm):
        assert HttpSignature.verify_request(request, public_key) is True


@pytest.mark.parametrize('algorithm', ['hs2019', None], ids=['hs2019', 'algorithm absent'])
def test_a_pkcs1v15_signature_still_verifies_under_hs2019(app, algorithm):
    """What fediverse servers (Lemmy and GoToSocial among them) actually send under hs2019, so it stays accepted."""
    private_key, public_key = a_keypair()
    with _signed_context(app, _pkcs1v15, private_key, STANDARD, _standard_lines(), algorithm=algorithm):
        assert HttpSignature.verify_request(request, public_key) is True


def test_rsa_sha256_names_pkcs1v15_alone(app):
    """rsa-sha256 is one scheme, not a hint: a PSS signature labelled rsa-sha256 does not verify."""
    private_key, public_key = a_keypair()
    with _signed_context(app, _pss_sha512, private_key, STANDARD, _standard_lines(), algorithm='rsa-sha256'):
        with pytest.raises(VerificationError, match='Signature mismatch'):
            HttpSignature.verify_request(request, public_key)


def test_an_ed25519_key_verifies_under_hs2019_and_not_under_rsa_sha256(app):
    key = ed25519.Ed25519PrivateKey.generate()
    private_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode('ascii')
    public_key = key.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')

    def sign(pem, data):
        return serialization.load_pem_private_key(pem.encode('ascii'), password=None).sign(data)

    with _signed_context(app, sign, private_key, STANDARD, _standard_lines()):
        assert HttpSignature.verify_request(request, public_key) is True
    with _signed_context(app, sign, private_key, STANDARD, _standard_lines(), algorithm='rsa-sha256'):
        with pytest.raises(VerificationFormatError, match='does not match an ed25519 key'):
            HttpSignature.verify_request(request, public_key)


def test_absent_headers_means_created_alone(app):
    """Section 2.1.6: with no headers parameter a verifier acts as if it named `(created)` alone."""
    private_key, public_key = a_keypair()
    with _signed_context(app, _pkcs1v15, private_key, None, [f'(created): {NOW}'], params=f'created={NOW}'):
        assert HttpSignature.verify_request(request, public_key, now=NOW) is True


def test_absent_headers_and_no_created_parameter_is_a_format_error(app):
    private_key, public_key = a_keypair()
    with _signed_context(app, _pkcs1v15, private_key, None, ['date: x']):
        with pytest.raises(VerificationFormatError, match=r'lists \(created\) but has no created'):
            HttpSignature.verify_request(request, public_key)


@pytest.mark.parametrize('pseudo', ['(created)', '(expires)'])
def test_created_or_expires_signed_with_rsa_sha256_is_an_error(app, pseudo):
    """Section 2.3: (created) or (expires) with an rsa-* algorithm MUST be an error; only hs2019 or no algorithm
    carries them.
    """
    private_key, public_key = a_keypair()
    names = ['(request-target)', pseudo]
    lines = ['(request-target): post /inbox', f'{pseudo}: {NOW}']
    with _signed_context(app, _pkcs1v15, private_key, names, lines, algorithm='rsa-sha256',
                         params=f'{pseudo[1:-1]}={NOW}'):
        with pytest.raises(VerificationFormatError, match=r'rsa-sha256 cannot sign \(created\) or \(expires\)'):
            HttpSignature.verify_request(request, public_key, now=NOW)


def test_a_headers_parameter_listing_nothing_is_a_format_error(app):
    with pytest.raises(VerificationFormatError, match='list nothing'):
        HttpSignature.parse_signature(f'keyId="{KEY_ID}",headers="",signature="YWJj"')


@pytest.mark.parametrize('algorithm', ['ed25519', 'hmac-sha256', 'rsa-sha512', 'HS2019'])
def test_an_algorithm_named_but_not_supported_is_refused(app, algorithm):
    private_key, public_key = a_keypair()
    with _signed_context(app, _pkcs1v15, private_key, STANDARD, _standard_lines(), algorithm=algorithm):
        with pytest.raises(VerificationFormatError, match='Unknown signature algorithm'):
            HttpSignature.verify_request(request, public_key)


@pytest.mark.parametrize('environ', [
    {'RAW_URI': '/u/caf%C3%A9/inbox?page=%41'},
    {'RAW_URI': '', 'REQUEST_URI': '/u/caf%C3%A9/inbox?page=%41'},
    {'RAW_URI': 'https://test.piefed.local/u/caf%C3%A9/inbox?page=%41'},
], ids=['RAW_URI (gunicorn)', 'REQUEST_URI', 'absolute-form'])
def test_a_percent_encoded_path_is_verified_as_sent(app, environ):
    """A peer signs the target as it goes on the wire, but WSGI percent-decodes request.path, which would never match.
    The server's raw request URI is read instead.
    """
    private_key, public_key = a_keypair()
    path = '/u/caf%C3%A9/inbox?page=%41'
    with _signed_context(app, _pkcs1v15, private_key, STANDARD, _standard_lines(path), path=path, environ=environ):
        assert request.path == '/u/café/inbox'
        assert raw_request_target(request) == path
        assert raw_request_target(request, with_query=False) == '/u/caf%C3%A9/inbox'
        assert HttpSignature.verify_request(request, public_key) is True


def test_without_a_raw_uri_the_decoded_path_is_all_there_is(app):
    with app.test_request_context('/inbox', query_string='a=1', environ_overrides={'RAW_URI': '', 'REQUEST_URI': ''}):
        assert raw_request_target(request) == '/inbox?a=1'
        assert raw_request_target(request, with_query=False) == '/inbox'


def test_a_raw_uri_with_an_empty_query_is_the_path_alone(app):
    with app.test_request_context('/inbox', environ_overrides={'RAW_URI': '/inbox?'}):
        assert raw_request_target(request) == '/inbox'


def test_an_absolute_form_raw_uri_with_no_path_is_the_root(app):
    with app.test_request_context('/', environ_overrides={'RAW_URI': 'https://test.piefed.local'}):
        assert raw_request_target(request) == '/'


def test_the_rfc9421_target_uri_keeps_the_path_as_sent(app):
    """RFC 9421's @target-uri and @path need the raw path too."""
    with app.test_request_context('/u/caf%C3%A9/inbox', environ_overrides={'RAW_URI': '/u/caf%C3%A9/inbox'}):
        assert _target_uri(request).endswith('/u/caf%C3%A9/inbox')


@pytest.mark.parametrize('uri, host', [
    ('https://peer.example/inbox', 'peer.example'),
    ('https://peer.example:8443/inbox', 'peer.example:8443'),
    ('https://peer.example:443/inbox', 'peer.example'),
    ('http://peer.example:80/inbox', 'peer.example'),
    ('http://peer.example:443/inbox', 'peer.example:443'),
    ('https://peer.example:80/inbox', 'peer.example:80'),
    ('https://PEER.Example:8443/inbox', 'peer.example:8443'),
    ('https://[2001:db8::1]:8443/inbox', '[2001:db8::1]:8443'),
    ('https://[2001:db8::1]/inbox', '[2001:db8::1]'),
    ('https://user@peer.example:8443/inbox', 'peer.example:8443'),
])
def test_the_host_header_is_the_target_authority(uri, host):
    """RFC 9110 section 7.2: Host is the target URI's authority, with a non-default port. A peer that pins its own
    Host, as this app does, refuses a bare hostname.
    """
    assert _host_header(urlparse(uri)) == host


def test_a_port_that_is_no_number_is_a_value_error():
    with pytest.raises(ValueError):
        _host_header(urlparse('https://peer.example:99999/inbox'))


def test_a_delivery_to_a_non_default_port_verifies_at_an_instance_on_that_port(app, monkeypatch):
    """End to end, Host pinning included: SERVER_NAME makes this app the peer on :8443."""
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'peer.example:8443')
    private_key, public_key = a_keypair()
    with patch('app.activitypub.signature._capped_request'):
        _uri, headers, body = HttpSignature.signed_request('https://peer.example:8443/inbox', {'type': 'Create'},
                                                           private_key, KEY_ID, send_via_async=True)
    assert headers['Host'] == 'peer.example:8443'
    with app.test_request_context('/inbox', method='POST', data=body, headers=headers):
        assert HttpSignature.verify_request(request, public_key) is True


# Appendix C, copied exactly: the test key (the draft calls it 2048-bit; it is 1024), the request every example uses,
# and the signatures the draft publishes for it.
APPENDIX_C_PUBLIC_KEY = '''-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDCFENGw33yGihy92pDjZQhl0C3
6rPJj+CvfSC8+q28hxA161QFNUd13wuCTUcq0Qd2qsBe/2hFyc2DCJJg0h1L78+6
Z4UMR7EOcpfdUE9Hf3m/hs+FUR45uBJeDK1HSFHD8bHKD6kv8FPGfJTotc+2xjJw
oYi+1hqp1fIekaxsyQIDAQAB
-----END PUBLIC KEY-----'''
APPENDIX_C_DATE = 'Sun, 05 Jan 2014 21:31:40 GMT'
APPENDIX_C_BODY = b'{"hello": "world"}'
APPENDIX_C_HEADERS = {'Host': 'example.com', 'Date': APPENDIX_C_DATE, 'Content-Type': 'application/json',
                      'Digest': 'SHA-256=X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE='}
C1_SIGNATURE = ('SjWJWbWN7i0wzBvtPl8rbASWz5xQW6mcJmn+ibttBqtifLN7Sazz6m79cNfwwb8DMJ5cou1s7uEGKKCs+FLEEaDV5lp7q25WqS+'
                'lavg7T8hc0GppauB6hbgEKTwblDHYGEtbGmtdHgVCk9SuS13F0hZ8FD0k/5OxEPXe5WozsbM=')
C2_SIGNATURE = ('qdx+H7PHHDZgy4y/Ahn9Tny9V3GP6YgBPyUXMmoxWtLbHpUnXS2mg2+SbrQDMCJypxBLSPQR2aAjn7ndmw2iicw3HMbe8VfEdKFYR'
                'qzic+efkb3nndiv/x1xSHDJWeSWkx3ButlYSuBskLu6kd9Fswtemr3lgdDEmn04swr2Os0=')
C3_SIGNATURE = ('vSdrb+dS3EceC9bcwHSo4MlyKS59iFIrhgYkz8+oVLEEzmYZZvRs8rgOp+63LEM3v+MFHB32NfpB2bEKBIvB1q52LaEUHFv120V01'
                'IL+TAD48XaERZFukWgHoBTLMhYS2Gb51gWxpeIq8knRmPnYePbF5MOkR0Zkly4zKH7s1dE=')
APPENDIX_C_NOW = int(parsedate_to_datetime(APPENDIX_C_DATE).timestamp())


def _appendix_c_request(app, signature_header):
    """The request every Appendix C example signs, with the given Signature header."""
    return app.test_request_context('/foo?param=value&pet=dog', method='POST', data=APPENDIX_C_BODY,
                                    headers={**APPENDIX_C_HEADERS, 'Signature': signature_header})


def test_the_appendix_c2_basic_test_verifies_end_to_end(app, monkeypatch):
    """C.2, the Basic Test, passes precheck (at the draft's own Date) and verify_request as published, with this
    instance playing example.com.
    """
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'example.com')
    header = f'keyId="Test",algorithm="rsa-sha256",headers="(request-target) host date",signature="{C2_SIGNATURE}"'
    with _appendix_c_request(app, header):
        HttpSignature.precheck(request, now=APPENDIX_C_NOW)
        assert HttpSignature.verify_request(request, APPENDIX_C_PUBLIC_KEY, now=APPENDIX_C_NOW) is True


def test_the_appendix_c2_signature_does_not_verify_over_another_query(app, monkeypatch):
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'example.com')
    header = f'keyId="Test",algorithm="rsa-sha256",headers="(request-target) host date",signature="{C2_SIGNATURE}"'
    with app.test_request_context('/foo?param=value&pet=cat', method='POST', data=APPENDIX_C_BODY,
                                  headers={**APPENDIX_C_HEADERS, 'Signature': header}):
        with pytest.raises(VerificationError, match='Signature mismatch'):
            HttpSignature.verify_request(request, APPENDIX_C_PUBLIC_KEY)


@pytest.mark.parametrize('signature, cleartext', [
    (C1_SIGNATURE, f'date: {APPENDIX_C_DATE}'),
    (C3_SIGNATURE, '\n'.join(['(request-target): post /foo?param=value&pet=dog', 'host: example.com',
                              f'date: {APPENDIX_C_DATE}', 'content-type: application/json',
                              'digest: SHA-256=X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=',
                              'content-length: 18'])),
], ids=['C.1 default test', 'C.3 all headers test'])
def test_the_appendix_c_signing_strings_verify_as_printed(signature, cleartext):
    """C.1 and C.3 are checked at verify_signature, over the strings the draft prints, because they are not valid as
    complete requests under draft-12: C.1 relies on an older default (`date`) for an absent headers parameter, and
    C.3's header lists (created) and (expires), which its signing string leaves out.
    """
    HttpSignature.verify_signature(base64.b64decode(signature), cleartext, APPENDIX_C_PUBLIC_KEY)


def test_the_appendix_c1_header_as_published_is_refused_under_draft_12(app, monkeypatch):
    """With no headers parameter it means `(created)` alone, which rsa-sha256 may not sign. It must never pass as a
    signature over `date`.
    """
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'example.com')
    with _appendix_c_request(app, f'keyId="Test",algorithm="rsa-sha256",signature="{C1_SIGNATURE}"'):
        with pytest.raises(VerificationFormatError):
            HttpSignature.verify_request(request, APPENDIX_C_PUBLIC_KEY, now=APPENDIX_C_NOW)
