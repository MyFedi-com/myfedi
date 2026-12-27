"""The Signature request header as app/activitypub/signature.py reads it: headers in the shape that Mastodon, Lemmy,
Misskey and PieFed send, the `(created)` and `(expires)` pseudo-headers of hs2019 verified with a real key, and the
limits on those two times.
"""
import base64
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from flask import request

from app.activitypub.signature import HttpSignature, VerificationError, VerificationFormatError, signature_part
from tests.factories import a_keypair

SIG = base64.b64encode(b'not a real signature, only bytes to round-trip').decode('ascii')

SAMPLES = {
    'mastodon': (f'keyId="https://mastodon.social/users/Gargron#main-key",algorithm="rsa-sha256",'
                 f'headers="(request-target) host date digest content-type",signature="{SIG}"',
                 'https://mastodon.social/users/Gargron#main-key', 'rsa-sha256',
                 ['(request-target)', 'host', 'date', 'digest', 'content-type']),
    'lemmy': (f'keyId="https://lemmy.ml/u/nutomic#main-key",algorithm="hs2019",'
              f'headers="(request-target) content-type date digest host",signature="{SIG}"',
              'https://lemmy.ml/u/nutomic#main-key', 'hs2019',
              ['(request-target)', 'content-type', 'date', 'digest', 'host']),
    'misskey': (f'keyId="https://misskey.io/users/9abcdefghi#main-key",algorithm="rsa-sha256",'
                f'headers="(request-target) date host digest",signature="{SIG}"',
                'https://misskey.io/users/9abcdefghi#main-key', 'rsa-sha256',
                ['(request-target)', 'date', 'host', 'digest']),
    'piefed': (f'keyId="https://piefed.social/u/rimu#main-key",headers="(request-target) host date digest",'
               f'signature="{SIG}",algorithm="rsa-sha256"',
               'https://piefed.social/u/rimu#main-key', 'rsa-sha256',
               ['(request-target)', 'host', 'date', 'digest']),
    'hs2019 with pseudo-headers': (
        f'keyId="https://gts.example/users/a/main-key",algorithm="hs2019",created=1758240000,'
        f'expires=1758243600,headers="(request-target) (created) (expires) host digest",signature="{SIG}"',
        'https://gts.example/users/a/main-key', 'hs2019',
        ['(request-target)', '(created)', '(expires)', 'host', 'digest']),
}


@pytest.mark.parametrize('sample', SAMPLES.values(), ids=SAMPLES.keys())
def test_a_real_header_is_read_into_its_details(sample):
    header, key_id, algorithm, headers = sample

    details = HttpSignature.parse_signature(header)

    assert details == {'keyid': key_id, 'algorithm': algorithm, 'headers': headers,
                       'signature': base64.b64decode(SIG)}


@pytest.mark.parametrize('sample', SAMPLES.values(), ids=SAMPLES.keys())
def test_the_header_piefed_compiles_reads_back_the_same(sample):
    details = HttpSignature.parse_signature(sample[0])

    assert HttpSignature.parse_signature(HttpSignature.compile_signature(details)) == details


def test_the_pseudo_header_values_are_read_bare():
    header = SAMPLES['hs2019 with pseudo-headers'][0]

    assert (signature_part(header, 'created'), signature_part(header, 'expires')) == ('1758240000', '1758243600')
    assert signature_part(SAMPLES['mastodon'][0], 'created') == ''


@pytest.mark.parametrize('signature', ['abc', 'ab\u00e9cd==='])
def test_a_signature_that_is_not_base64_is_a_format_error(signature):
    """Bad padding and non-ASCII text fail in different ways inside base64, and neither may escape as another exception.
    """
    with pytest.raises(VerificationFormatError, match='not valid base64'):
        HttpSignature.parse_signature(f'keyId="k",algorithm="rsa-sha256",headers="host",signature="{signature}"')


def test_a_header_missing_its_signature_is_refused():
    with pytest.raises(VerificationError, match='Missing item from details'):
        HttpSignature.parse_signature('keyId="https://mastodon.social/users/Gargron#main-key",'
                                      'algorithm="rsa-sha256",headers="(request-target) host date"')


@pytest.mark.parametrize('genuine', [True, False])
def test_signed_headers_that_are_not_ascii_are_a_format_error(genuine):
    """Werkzeug reads header values as latin-1, so a peer can send a value that ASCII cannot hold. Even a genuine
    signature over it is refused.
    """
    private_key, public_key = a_keypair()
    cleartext = 'host: pi\u00e9fed.example'
    signature = serialization.load_pem_private_key(private_key.encode(), password=None).sign(
        cleartext.encode('utf-8'), padding.PKCS1v15(), hashes.SHA256()) if genuine else b'\x00' * 256
    with pytest.raises(VerificationFormatError, match='not ASCII'):
        HttpSignature.verify_signature(signature, cleartext, public_key)


NOW = 1_800_000_000   # the injected clock: 2027-01-15 08:00:00 UTC
CREATED, EXPIRES = NOW - 60, NOW + 3540


def _signed_inbox_request(app, signature_header_for, created=CREATED, expires=EXPIRES):
    """A request context for a signed inbox POST, and the public key that verifies it. `signature_header_for(names,
    signature, created, expires)` writes the header.
    """
    private_key, public_key = a_keypair()
    body = b'{"type": "Create"}'
    headers = {'Host': 'test.piefed.local', 'Digest': HttpSignature.calculate_digest(body),
               'Content-Type': 'application/activity+json'}
    names = ['(request-target)', '(created)', '(expires)', 'host', 'digest']
    cleartext = '\n'.join(['(request-target): post /inbox', f'(created): {created}',
                           f'(expires): {expires}', 'host: test.piefed.local',
                           f'digest: {headers["Digest"]}'])
    key = serialization.load_pem_private_key(private_key.encode('ascii'), password=None)
    signature = base64.b64encode(key.sign(cleartext.encode('ascii'), padding.PKCS1v15(),
                                          hashes.SHA256())).decode('ascii')
    headers['Signature'] = signature_header_for(' '.join(names), signature, created, expires)
    return app.test_request_context('/inbox', method='POST', headers=headers, data=body), public_key


def _bare(names, sig, created, expires):
    """A Signature header with created and expires as unquoted numbers."""
    return (f'keyId="https://gts.example/users/a/main-key",algorithm="hs2019",created={created},'
            f'expires={expires},headers="{names}",signature="{sig}"')


@pytest.mark.parametrize('shape', [
    _bare,
    lambda names, sig, created, expires: (f'keyId="https://gts.example/users/a/main-key",algorithm="hs2019",'
                                          f'created="{created}",expires="{expires}",headers="{names}",'
                                          f'signature="{sig}"'),
], ids=['bare numbers', 'quoted numbers'])
def test_an_hs2019_signature_over_created_and_expires_verifies(app, shape):
    context, public_key = _signed_inbox_request(app, shape)
    with context:
        assert HttpSignature.verify_request(request, public_key, now=NOW) is True


# The windows are the module's own for signature times: rfc9421.CREATED_MAX_SKEW_SECONDS (300) ahead and
# CREATED_MAX_AGE_SECONDS (3600) old for `created`, LD_SIGNATURE_EXPIRY_SKEW (5 minutes) past `expires`.
@pytest.mark.parametrize('created, expires, error', [
    (NOW - 3600, NOW + 60, None),
    (NOW + 300, NOW + 600, None),
    (NOW - 600, NOW - 300, None),
    (NOW - 3601, NOW + 60, 'Signature is too old'),
    (NOW + 301, NOW + 600, 'Signature is from the future'),
    (NOW - 600, NOW - 301, 'Signature has expired'),
    (1758240000, 1758243600, 'Signature is too old'),
], ids=['created at the age limit', 'created at the skew limit', 'expires at the skew limit', 'created too old',
        'created in the future', 'expired', 'the 2025 values the old row pinned'])
def test_created_and_expires_are_checked_against_the_clock(app, created, expires, error):
    """draft-cavage-12 sections 2.1.4 and 2.1.5. Without the check, a signature over `(created) (expires)` and no `date`
    could be replayed forever. Both sides of each window's edge are tried.
    """
    context, public_key = _signed_inbox_request(app, _bare, created, expires)
    with context:
        if error is None:
            assert HttpSignature.verify_request(request, public_key, now=NOW) is True
        else:
            with pytest.raises(VerificationError, match=error):
                HttpSignature.verify_request(request, public_key, now=NOW)


@pytest.mark.parametrize('parameters, error', [
    ({'created': str(NOW + 301)}, 'from the future'),
    ({'expires': str(NOW - 301)}, 'has expired'),
    ({'created': '1.5'}, 'created is not an integer'),
    ({'expires': 'soon'}, 'expires is not an integer'),
])
def test_a_time_parameter_is_checked_even_when_unsigned(parameters, error):
    """Refusing on an unsigned value is safe: a sender can only make its own request fail."""
    with pytest.raises(VerificationError, match=error):
        HttpSignature.check_signature_times(parameters, now=NOW)


def test_no_time_parameters_is_nothing_to_check():
    HttpSignature.check_signature_times({}, now=NOW)


def test_the_clock_is_read_when_none_is_injected():
    HttpSignature.check_signature_times({'created': str(int(time.time()))})


def test_a_signature_whose_created_was_altered_does_not_verify(app):
    context, public_key = _signed_inbox_request(
        app, lambda names, sig, created, expires: _bare(names, sig, created + 1, expires))
    with context:
        with pytest.raises(VerificationError, match='Signature mismatch'):
            HttpSignature.verify_request(request, public_key, now=NOW)
