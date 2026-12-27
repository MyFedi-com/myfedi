"""Random URLs through the link parsers of app/utils.py: domain_from_url, remove_tracking_from_link and the YouTube half
of fixup_url. No input may raise, except that domain_from_url may on a NUL (a known defect, counted as skipped). The
host that comes out must be the one that went in, apart from a leading `www.`, trailing dots and YouTube's hosts, which
may stand for each other.

urlparse raises ValueError for some hosts (an unbalanced IPv6 bracket, or characters that change under NFKC). Those
inputs are counted as `guarded`: the test asserts the function gave its safe answer. Every input must end in exactly one
of the counts, so the loops cannot pass without checking anything.

This is an ordinary test with a fixed seed. It uses atheris only to turn random bytes into values, because a real
libFuzzer session does its own tracing and cannot run under coverage. Such sessions, of other code, are started with
tests/fuzz/run_campaign.py.
"""
import random
from urllib.parse import urlparse

import atheris

from app.utils import domain_from_url, fixup_url, remove_tracking_from_link

ITERATIONS = 500

# A NUL in the host passes urlparse and is refused by the Postgres driver. domain_from_url lets that ValueError reach
# its caller on purpose.
_KNOWN_NUL_BYTE_DEFECT_MESSAGE_FRAGMENT = 'cannot contain NUL'


def _is_known_nul_byte_defect(exc: Exception) -> bool:
    """Whether `exc` is the driver's refusal of a NUL. It matches the message because catching every ValueError would
    also hide a new defect.
    """
    return (isinstance(exc, ValueError)
            and _KNOWN_NUL_BYTE_DEFECT_MESSAGE_FRAGMENT in str(exc))


def _random_url(fdp: atheris.FuzzedDataProvider) -> str:
    """A plausible URL made from the provider's bytes. It favours the hosts the parsers treat specially, so that those
    branches run often, beside arbitrary unicode hosts, which urlparse may refuse.
    """
    scheme = fdp.PickValueInList(['http', 'https', 'ftp', ''])
    host_kind = fdp.ConsumeIntInRange(0, 4)
    if host_kind == 0:
        host = 'youtu.be'
    elif host_kind == 1:
        host = 'www.' + fdp.ConsumeUnicodeNoSurrogates(10)
    elif host_kind == 2:
        host = 'youtube.com'
    elif host_kind == 3:
        host = fdp.PickValueInList(
            ['m.youtube.com', 'music.youtube.com', 'www.youtube.com'])
    else:
        host = fdp.ConsumeUnicodeNoSurrogates(20)
    path = fdp.ConsumeUnicodeNoSurrogates(20)
    query = fdp.ConsumeUnicodeNoSurrogates(20)
    url = f'{scheme}://{host}/{path}'
    if query:
        url += '?' + query
    return url


def _fuzzed_urls(seed: int, count: int):
    """`count` URLs that are the same on every run for the same `seed`."""
    rng = random.Random(seed)
    for _ in range(count):
        data = rng.randbytes(rng.randint(0, 80))
        yield _random_url(atheris.FuzzedDataProvider(data))


class TestDomainFromUrlHasNoHostConfusion:
    """The recorded Domain.name is the parsed hostname without trailing dots and a leading `www.`, with youtu.be as
    youtube.com.
    """

    def test_no_unhandled_exception_and_no_host_confusion(self, app, db_session):
        checked = guarded = skipped = 0
        for url in _fuzzed_urls(seed=1234, count=ITERATIONS):
            try:
                domain = domain_from_url(url, create=True)
            except ValueError as e:
                if not _is_known_nul_byte_defect(e):
                    raise
                skipped += 1
                continue

            try:
                hostname = urlparse(url.lower()).hostname
            except ValueError:
                # The oracle has no host to compare, so what is left to check is the safe answer.
                assert domain is None, (
                    f'host confusion: {url!r} is unparseable, but was recorded '
                    f'as {domain.name!r}')
                guarded += 1
                continue

            expected = (hostname or '').rstrip('.')  # a host of dots alone is no host
            if not expected:
                assert domain is None
                checked += 1
                continue

            if expected.startswith('www.'):
                expected = expected[4:]
            if expected == 'youtu.be':
                expected = 'youtube.com'

            assert domain is not None, (
                f'a parseable hostname {hostname!r} produced no Domain row for {url!r}')
            assert domain.name == expected, (
                f'host confusion: {url!r} parsed to hostname {hostname!r} but '
                f'was recorded as {domain.name!r}, expected {expected!r}')
            checked += 1

        print(f'domain_from_url: {checked} checked, {guarded} guarded (unparseable '
              f'netloc, safe value asserted), {skipped} skipped (known NUL-byte defect)')
        # The last one proves that the generator still makes hosts urlparse refuses.
        assert checked + guarded + skipped == ITERATIONS
        assert checked > 0
        assert guarded > 0


class TestRemoveTrackingFromLinkHasNoHostConfusion:
    """Every link but a youtu.be one must come back exactly as it was."""

    def test_no_unhandled_exception_and_no_host_confusion(self, app):
        checked = guarded = 0
        for url in _fuzzed_urls(seed=5678, count=ITERATIONS):
            result = remove_tracking_from_link(url)

            try:
                input_host = urlparse(url).netloc
            except ValueError:
                # The oracle has no host to compare, so what is left to check is the safe answer.
                assert result == url, (
                    f'host confusion: unparseable link {url!r} was altered to {result!r}')
                guarded += 1
                continue

            if input_host == 'youtu.be':
                result_host = urlparse(result).netloc
                assert result_host == 'youtube.com', (
                    f'host confusion: youtu.be link {url!r} rewritten to '
                    f'host {result_host!r}, not youtube.com')
            else:
                assert result == url, (
                    f'host confusion: non-youtu.be link {url!r} was altered to {result!r}')
            checked += 1

        print(f'remove_tracking_from_link: {checked} checked, {guarded} guarded '
              f'(unparseable netloc, safe value asserted)')
        assert checked + guarded == ITERATIONS
        assert checked > 0
        assert guarded > 0


class TestFixupUrlParsingHasNoHostConfusion:
    """Only the YouTube forms. Links shaped like a PeerTube video are left out, because for those fixup_url reads the
    database and may fetch the link.
    """

    _YOUTUBE_DOMAINS = {'www.youtube.com', 'm.youtube.com', 'music.youtube.com',
                        'youtube.com', 'youtu.be'}

    def test_no_unhandled_exception_and_no_host_confusion(self, app):
        checked = guarded = excluded = 0
        for url in _fuzzed_urls(seed=91011, count=ITERATIONS):
            if len(url) > 25 and url[-25:][:3] == '/w/':
                excluded += 1
                continue

            with app.test_request_context('/'):
                thumbnail_url, embed_url = fixup_url(url)

            try:
                input_host = urlparse(url).netloc
            except ValueError:
                # The oracle has no host to compare, so what is left to check is the safe answer.
                assert thumbnail_url == url and embed_url == url, (
                    f'host confusion: unparseable link {url!r} was rewritten to '
                    f'thumbnail={thumbnail_url!r} embed={embed_url!r}')
                guarded += 1
                continue

            if input_host not in self._YOUTUBE_DOMAINS:
                assert thumbnail_url == url and embed_url == url, (
                    f'host confusion: non-YouTube link {url!r} was rewritten '
                    f'to thumbnail={thumbnail_url!r} embed={embed_url!r}')
            else:
                # The form of a YouTube link may change, but never to an unrelated host.
                for candidate in (thumbnail_url, embed_url):
                    if candidate in ('', url):
                        continue
                    candidate_host = urlparse(candidate).netloc
                    assert candidate_host in self._YOUTUBE_DOMAINS, (
                        f'host confusion: YouTube link {url!r} produced '
                        f'{candidate!r}, resolving to host {candidate_host!r}')
            checked += 1

        print(f'fixup_url: {checked} checked, {guarded} guarded (unparseable netloc, '
              f'safe value asserted), {excluded} excluded (peertube-shaped, DB/network)')
        assert checked + guarded + excluded == ITERATIONS
        assert checked > 0
        assert guarded > 0
