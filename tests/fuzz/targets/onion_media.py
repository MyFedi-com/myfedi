"""Property checks for the onion remote-media proxy (app/storefront_links.py and app/onion_media.py).

On an onion storefront every remote media URL a page carries must point at the signed proxy, and the server may fetch
only URLs it signed. No database and no network: the domain registry is swapped for one with SERVER_NAME alone and S3
is unset for the duration.
"""

import re
from contextlib import contextmanager
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from flask import current_app

import app.storefront as storefront
from app.onion_media import proxy_url, remote_for
from app.storefront import DomainInfo
from tests.fuzz.targets._target import Target
from tests.fuzz.targets.signatures import _fields, _text
from tests.fuzz.targets.urls import _no_domain_rows
from app import storefront_links

MAX_INPUT = 4096
ONION = DomainInfo('fuzzfuzzfuzzfuzz.onion', 'http', False, False, True, None, 2)
PROXY_PATH = re.compile(r'/onion_media/([0-9a-f]{64})/([A-Za-z0-9_-]*)')
_MEDIA_URL_ATTRS = ('src', 'poster')


@contextmanager
def _s3_unset():
    """Unset S3_PUBLIC_URL, so the rewrite treats no host as the media store."""
    config = current_app.config
    had, saved = 'S3_PUBLIC_URL' in config, config.get('S3_PUBLIC_URL')
    config['S3_PUBLIC_URL'] = ''
    try:
        yield
    finally:
        if had:
            config['S3_PUBLIC_URL'] = saved
        else:
            del config['S3_PUBLIC_URL']


def _assert_proxied_or_local(value: str, where: str) -> None:
    """Assert a URL is local, or a signed proxy URL that reads back as an absolute http(s) one."""
    match = PROXY_PATH.fullmatch(value)
    if match:
        remote = remote_for(*match.groups())
        assert remote is not None, f'{where}: {value!r} is proxy-shaped but not signed'
        assert proxy_url(remote) == value, f'{where}: {value!r} does not round-trip'
        parts = urlsplit(remote)
        assert parts.scheme in ('http', 'https') and parts.netloc, f'{where}: proxied {remote!r} is not absolute http(s)'
        return
    assert not storefront_links._is_remote(value), f'{where}: remote {value!r} left as written'


def check_onion_media_rewrite(data: bytes) -> None:
    """Random HTML: no remote embed survives, and every media and style URL is local or proxied."""
    body = _text(data[:MAX_INPUT])
    with _no_domain_rows(), _s3_unset():
        out = storefront_links.rewrite_links(body, ONION)
    assert isinstance(out, str)
    soup = BeautifulSoup(out, 'html.parser', on_duplicate_attribute='ignore')
    for tag in soup.find_all(True):
        for name in ('src', 'data'):
            if tag.name in storefront_links._EMBED_TAGS and isinstance(tag.get(name), str):
                assert not storefront_links._is_remote(tag[name]), f'{tag.name} {name}={tag[name]!r} survived'
        if tag.name in storefront_links._PROXIED_TAGS:
            for name, value in tag.attrs.items():
                if not isinstance(value, str):
                    continue
                if name in _MEDIA_URL_ATTRS or name.startswith('data-'):
                    _assert_proxied_or_local(value, f'<{tag.name} {name}>')
                elif name == 'srcset':
                    for start, end in storefront_links._srcset_urls(value):
                        _assert_proxied_or_local(value[start:end], f'<{tag.name} srcset>')
        style = tag.get('style')
        if isinstance(style, str):
            for url in storefront_links._css_urls(style):
                _assert_proxied_or_local(url.strip('\'" '), f'<{tag.name} style>')


def check_onion_media_signature(data: bytes) -> None:
    """Only the signature proxy_url makes for a key verifies, and a genuine proxy URL round-trips."""
    sig, key = _fields(data[:MAX_INPUT], 2)
    sig, key = _text(sig), _text(key)
    remote = remote_for(sig, key)
    assert remote is None or isinstance(remote, str), f'remote_for gave {remote!r}'
    if remote is not None:
        assert PROXY_PATH.fullmatch(proxy_url(remote)).group(1) == sig, f'{sig!r}/{key!r} verified as {remote!r}'
    genuine = proxy_url(_text(data[:MAX_INPUT]))
    assert remote_for(*PROXY_PATH.fullmatch(genuine).groups()) == _text(data[:MAX_INPUT])


def check_onion_media_fetchable(data: bytes) -> None:
    """What the proxy may fetch is an absolute http(s) URL that a browser and the proxy's client read alike."""
    url = _text(data[:MAX_INPUT])
    fetched = storefront_links._fetchable(url)
    if fetched is None:
        return
    parts = urlsplit(fetched)
    assert parts.scheme in ('http', 'https') and parts.netloc, f'_fetchable({url!r}) = {fetched!r}'
    assert fetched.startswith(f'{parts.scheme}://'), f'_fetchable({url!r}) = {fetched!r}'
    assert '\\' not in fetched and fetched == fetched.strip(), f'_fetchable({url!r}) = {fetched!r}'


def check_onion_media_style(data: bytes) -> None:
    """Every url(...) in a rewritten style is local or proxied."""
    style = _text(data[:MAX_INPUT])
    with _no_domain_rows(), _s3_unset():
        out = storefront_links._proxied_style(style)
        assert out is None or isinstance(out, str)
        if out is not None:
            for url in storefront_links._css_urls(out):
                _assert_proxied_or_local(url.strip('\'" '), 'style')


TARGETS = [
    Target(name='onion_media_rewrite', check=check_onion_media_rewrite, surface='urls', budget_ms=None, needs_app=True),
    Target(name='onion_media_signature', check=check_onion_media_signature, surface='urls', budget_ms=None,
           needs_app=True),
    Target(name='onion_media_fetchable', check=check_onion_media_fetchable, surface='urls', budget_ms=None,
           needs_app=False),
    Target(name='onion_media_style', check=check_onion_media_style, surface='urls', budget_ms=None, needs_app=True),
]
