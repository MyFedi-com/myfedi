"""url_needs_archive (app/post/util.py) decides whether a post's link is offered with an archive link: its host must be
on the paywalled list, and the url must carry no code that already unlocks the article.
"""
from app.post.util import url_needs_archive


class TestHostIsNotMangled:
    """Only a leading 'www.' is dropped. Removing every 'www.' in the url would turn one host into another."""

    def test_an_interior_www_does_not_produce_a_false_positive(self):
        """Removing the interior 'www.' would make this host 'nytimes.com'."""
        assert url_needs_archive('https://nywww.times.com/x') is False

    def test_an_interior_www_does_not_produce_a_false_negative(self):
        """This does not detect the mangling by itself: 'anytimes.com', the mangled host, is not on the list either."""
        assert url_needs_archive('https://awww.nytimes.com/x') is False


class TestLeadingWwwIsStripped:
    """The usual spelling of a paywalled site still matches the list."""

    def test_www_prefixed_paywalled_host_still_needs_archive(self):
        assert url_needs_archive('https://www.nytimes.com/x') is True


class TestBarePaywalledHost:
    """A listed host as it stands on the list."""

    def test_bare_paywalled_host_needs_archive(self):
        assert url_needs_archive('https://nytimes.com/x') is True


class TestExemptions:
    """Links that already carry an unlock or gift code."""

    def test_nytimes_with_unlocked_article_code_is_exempt(self):
        assert url_needs_archive('https://nytimes.com/x?unlocked_article_code=abc') is False

    def test_theatlantic_with_gift_is_exempt(self):
        assert url_needs_archive('https://theatlantic.com/x?gift=abc') is False


class TestNonPaywalledHost:
    """A host that is not on the list."""

    def test_non_paywalled_host_does_not_need_archive(self):
        assert url_needs_archive('https://example.com/x') is False


class TestFalsyInput:
    """A post without a url."""

    def test_empty_string(self):
        assert url_needs_archive('') is False

    def test_none(self):
        assert url_needs_archive(None) is False


class TestHostlessUrlReachesTheGuards:
    """Two failures with a handler each. 'not-a-url' parses but its hostname is None, so `.lower()` raises
    AttributeError. 'https://[::1/x' is refused by urlparse itself, with ValueError.
    """

    def test_a_url_with_no_hostname_is_handled(self):
        assert url_needs_archive('not-a-url') is False

    def test_a_malformed_bracketed_host_is_handled(self):
        assert url_needs_archive('https://[::1/x') is False
