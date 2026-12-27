"""domain_from_url decides which Domain row a post is attributed to. That row carries the site-wide ban and is what a
user's own block points at, so a wrong name means a ban or block that misses, or that hits another site.
"""
from app import db
from app.utils import domain_from_url, domain_refused
from app.url_checks import canonical_host, domain_name_from_url
from tests.factories import make_domain


class TestHostIsNotMangled:
    """Only a leading `www.` label may go, never the same letters elsewhere in the host."""

    def test_an_interior_www_is_not_stripped(self, app, db_session):
        domain = domain_from_url('https://awww.evil.example/post/1')
        assert domain.name == 'awww.evil.example'

    def test_two_distinct_hosts_do_not_collide(self, app, db_session):
        """If both became `aevil.example` they would share one row, and banning either would ban both."""
        first = domain_from_url('https://awww.evil.example/a')
        second = domain_from_url('https://aevil.example/a')
        assert first.id != second.id
        assert {first.name, second.name} == {'awww.evil.example', 'aevil.example'}


class TestLeadingWwwIsStripped:
    """A site with and without `www.` is one site."""

    def test_a_leading_www_is_removed(self, app, db_session):
        domain = domain_from_url('https://www.example.com/a')
        assert domain.name == 'example.com'

    def test_www_and_bare_host_share_one_row(self, app, db_session):
        bare = domain_from_url('https://example.com/a')
        with_www = domain_from_url('https://www.example.com/b')
        assert bare.id == with_www.id


class TestYoutubeAlias:
    """The short links of YouTube belong to youtube.com."""

    def test_youtu_be_is_recorded_as_youtube_com(self, app, db_session):
        domain = domain_from_url('https://youtu.be/dQw4w9WgXcQ')
        assert domain.name == 'youtube.com'


class TestCreateFlag:
    """`create=False` only looks a domain up."""

    def test_create_false_returns_none_when_no_row_exists(self, app, db_session):
        assert domain_from_url('https://never-seen.example/a', create=False) is None

    def test_create_false_returns_an_existing_row(self, app, db_session):
        existing = make_domain('seen.example')
        assert domain_from_url('https://seen.example/a', create=False).id == existing.id

    def test_create_true_makes_the_row(self, app, db_session):
        domain = domain_from_url('https://fresh.example/a')
        assert domain is not None and domain.name == 'fresh.example'


class TestUnparseable:
    """A url with no host gives None rather than an error or a row with an empty name."""

    def test_a_url_with_no_host_returns_none(self, app, db_session):
        assert domain_from_url('not-a-url', create=False) is None

    def test_an_empty_string_returns_none(self, app, db_session):
        assert domain_from_url('', create=False) is None


class TestIpv6Literals:
    """An IPv6 literal is filed under ipaddress's compressed form, without brackets as urlparse gives every host, so the
    spellings a browser reads as one address share one row and one ban.
    """

    def test_spellings_of_one_address_share_one_row(self, app, db_session):
        rows = [domain_from_url(url) for url in
                ('https://[::1]/a', 'https://[0:0::1]/b', 'https://[0:0:0:0:0:0:0:1]:8080/', 'http://[0::0:1]/')]
        assert {row.id for row in rows} == {rows[0].id}
        assert rows[0].name == '::1'

    def test_upper_case_hex_is_the_same_address(self, app, db_session):
        assert domain_from_url('https://[2001:DB8::0:1]/').name == '2001:db8::1'

    def test_a_host_that_is_no_address_is_left_as_it_is(self, app, db_session):
        assert domain_name_from_url('https://example.com:8080/') == 'example.com'
        assert domain_name_from_url('') is None
        assert domain_name_from_url('https://[::1/x') is None
        assert domain_name_from_url('mailto:a@example.com') is None


class TestTrailingDot:
    """`banned.example.` is `banned.example` written as a fully qualified name. A browser opens the same site, so a link
    spelled that way is filed under the same row and held to the same ban.
    """

    def test_a_trailing_dot_is_not_part_of_the_name(self, app, db_session):
        assert domain_name_from_url('https://example.com./a') == 'example.com'
        assert domain_name_from_url('https://www.example.com.:8080/') == 'example.com'
        assert domain_name_from_url('https://youtu.be./x') == 'youtube.com'

    def test_a_host_of_dots_alone_is_no_host(self, app, db_session):
        assert domain_name_from_url('https://./') is None
        assert domain_from_url('https://./') is None

    def test_a_ban_holds_for_the_dotted_spelling(self, app, db_session):
        banned = domain_from_url('https://banned.example/')
        banned.banned = True
        db.session.commit()

        assert domain_from_url('https://banned.example./post').id == banned.id
        assert domain_refused(domain_from_url('https://banned.example./post'))

    def test_the_pages_dev_rule_holds_for_the_dotted_spelling(self, app, db_session):
        assert domain_refused(domain_from_url('https://pet.pages.dev./'))


class TestCanonicalHost:
    """canonical_host gives the spellings of one IPv6 address one form, and leaves everything else alone."""
    def test_ipv6_literals_with_or_without_brackets(self):
        assert canonical_host('[0:0::1]') == canonical_host('0:0:0:0:0:0:0:1') == '::1'
        assert canonical_host('[::FFFF:7F00:1]') == canonical_host('::ffff:127.0.0.1')

    def test_anything_else_is_unchanged(self):
        for host in ('example.com', 'example.com:8080', '1.2.3.4', '[zzz]', 'a:b', ''):
            assert canonical_host(host) == host
