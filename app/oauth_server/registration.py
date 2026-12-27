"""What an app registers, checked: its redirect URIs and website, for Mastodon registration (app.oauth_server.routes)
and a Client ID Metadata Document (app.oauth_server.cimd) alike."""
from urllib.parse import urlsplit

OOB = 'urn:ietf:wg:oauth:2.0:oob'
REFUSED_SCHEMES = frozenset(('javascript', 'data', 'vbscript', 'file', 'blob'))


class Invalid(ValueError):
    """A registration refused. Its text goes to the app's developer, or to the log for a metadata document."""


def redirect_uri(uri) -> str:
    """`uri` if an app may be sent back to it: OOB, or an absolute URI with no fragment, a host for http(s), and no
    scheme a browser would run or read locally."""
    if not isinstance(uri, str):
        raise Invalid('Redirect URI must be a string')
    if uri == OOB:
        return uri
    if len(uri) > 2000:
        raise Invalid('Redirect URI is too long')
    if any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7f for character in uri):
        raise Invalid('Redirect URI must not contain whitespace')   # stored one per line
    try:
        parts = urlsplit(uri)
    except ValueError:
        raise Invalid('Redirect URI must be an absolute URI') from None
    scheme = parts.scheme.lower()
    if not scheme or not (parts.netloc or parts.path) or scheme in REFUSED_SCHEMES:
        raise Invalid('Redirect URI must be an absolute URI')
    if parts.fragment or '#' in uri:
        raise Invalid('Redirect URI must not contain a fragment')
    if scheme in ('http', 'https') and not parts.hostname:
        raise Invalid('Redirect URI must be an absolute URI')
    return uri


def website(value) -> str | None:
    """An absolute http(s) URL with a host, or None: the consent page links to it."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 1024:
        raise Invalid('Website is invalid')
    try:
        parts = urlsplit(value)
    except ValueError:
        raise Invalid('Website is invalid') from None
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        raise Invalid('Website is invalid')
    return value


def redirect_uris(value) -> list[str]:
    """The redirect URIs an app registers, from a list or a whitespace-separated string, each checked. An empty
    one is refused."""
    if isinstance(value, str):
        value = value.split()
    if not isinstance(value, list) or not value:
        raise Invalid("Redirect URI can't be blank")
    return [redirect_uri(uri) for uri in value]
