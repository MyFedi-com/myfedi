"""`urlparse` raises ValueError on some netlocs, and `httpx` raises InvalidURL on some while it builds a request. Urls
come from members' forms and from peers, so the url helpers must answer for such a url as for one they cannot use, and
`get_request` must raise the HTTPError its callers catch.

Most helpers have two classes of tests. One feeds the helper malformed urls. The other feeds it ordinary ones, because
an `except` around too much code would pass the first class and break the helper. Also here are the listing that shows a
stored malformed url, and the federation gate that reads an actor url.
"""
import httpx
import pytest

from app import db
from app.activitypub.objects import extract_domain_and_actor
from app.constants import POST_TYPE_VIDEO
from app.models import Domain, Post
from app.post.util import url_needs_archive
from app.utils import (domain_from_url, fixup_url, get_request, inbox_domain,
                       instance_allowed, is_image_url,
                       is_video_hosting_site, is_video_url,
                       mime_type_using_head, mimetype_from_url,
                       remove_tracking_from_link)
from tests.factories import (make_community, make_instance, make_post,
                            make_user)

# Every shape that makes urlparse itself raise. Each helper is run over the whole list.
MALFORMED = [
    'https://[::1/x',            # unterminated IPv6 bracket
    'http://[abc',               # bracket, not even an address
    'http://[1::2::3]',          # two '::' runs
    'http://exa℀mple.com/',  # fails urllib's NFKC confusability check
]

# urlparse accepts this; only reading `.port` raises. See TestAnOutOfRangePortIsNotAffected.
OUT_OF_RANGE_PORT = 'http://example.com:99999/'


class TestDomainFromUrlSurvivesAMalformedNetloc:
    """No domain, as for a url with no hostname."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_yields_no_domain(self, url, app, db_session):
        assert domain_from_url(url, create=True) is None

    def test_no_domain_row_is_created_for_a_malformed_netloc(self, app, db_session):
        """Nor a row named after the broken host."""
        before = db_session.query(Domain).count()
        for url in MALFORMED:
            assert domain_from_url(url, create=True) is None
        assert db_session.query(Domain).count() == before


class TestDomainFromUrlStillAttributesOrdinaryUrls:
    """A helper that answered None for everything would silently stop filing posts under their domain, which domain bans
    and blocks act on.
    """

    def test_an_ordinary_url_still_gets_its_domain(self, app, db_session):
        assert domain_from_url('https://example.com/post/1').name == 'example.com'

    def test_a_leading_www_is_still_stripped(self, app, db_session):
        assert domain_from_url('https://www.example.com/a').name == 'example.com'

    def test_youtu_be_is_still_aliased(self, app, db_session):
        assert domain_from_url('https://youtu.be/abc123').name == 'youtube.com'

    def test_a_hostless_url_still_returns_none(self, app, db_session):
        assert domain_from_url('not a url at all') is None

    def test_an_ipv6_literal_that_is_well_formed_still_parses(self, app, db_session):
        """Only the bracketed hosts that urlparse refuses are refused."""
        assert domain_from_url('https://[::1]/x').name == '::1'


class TestDomainFromUrlAndANulByteInTheHost:
    """urlparse accepts a NUL in the host; the Postgres driver refuses it, also with a ValueError. The guard covers only
    the parse, so that real database errors are not swallowed. This test records that the NUL still reaches the driver.
    """

    def test_a_nul_byte_in_the_host_still_reaches_the_database_driver(self, app, db_session):
        with pytest.raises(ValueError, match='NUL'):
            domain_from_url('http://ex\x00ample.com/p', create=True)


class TestRemoveTrackingFromLinkSurvivesAMalformedNetloc:
    """The url unchanged, as for any link it does not rewrite."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_comes_back_unchanged(self, url, app):
        assert remove_tracking_from_link(url) == url


class TestRemoveTrackingFromLinkStillRewritesYoutuBe:
    """A guard that swallowed everything would return every url unchanged, so only a rewritten link tells the two apart.
    """

    def test_a_youtu_be_link_is_still_canonicalised(self, app):
        assert remove_tracking_from_link('https://youtu.be/abc123') == \
            'https://youtube.com/watch?v=abc123'

    def test_a_youtu_be_timestamp_is_still_preserved(self, app):
        assert remove_tracking_from_link('https://youtu.be/abc123?t=42') == \
            'https://youtube.com/watch?v=abc123&start=42'

    def test_an_unrelated_link_is_still_returned_unchanged(self, app):
        url = 'https://example.com/article?utm_source=x'
        assert remove_tracking_from_link(url) == url


class TestFixupUrlSurvivesAMalformedNetloc:
    """The url twice, as for any host that is not YouTube's."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_passes_through_in_both_slots(self, url, app):
        with app.test_request_context('/'):
            assert fixup_url(url) == (url, url)


class TestFixupUrlStillRewritesYoutubeLinks:
    """The url twice is also the ordinary answer for another host, so only YouTube links show that the guard is not too
    wide.
    """

    @pytest.mark.parametrize('url,video_id', [
        ('https://www.youtube.com/watch?v=abc123', 'abc123'),
        ('https://youtube.com/shorts/abc123', 'abc123'),
        ('https://youtu.be/abc123', 'abc123'),
    ])
    def test_a_youtube_url_still_yields_thumbnail_and_embed(self, url, video_id, app):
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert thumbnail == f'https://youtu.be/{video_id}'
        assert embed == f'https://www.youtube.com/watch?v={video_id}'

    def test_a_non_youtube_url_still_passes_through(self, app):
        with app.test_request_context('/'):
            assert fixup_url('https://example.com/article') == \
                ('https://example.com/article', 'https://example.com/article')


class TestUrlNeedsArchiveSurvivesAMalformedNetloc:
    """No archive link, as for a site that is not paywalled."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_does_not_need_an_archive_link(self, url):
        assert url_needs_archive(url) is False


class TestUrlNeedsArchiveStillDetectsPaywalledSites:
    """The paywalled hosts and their exemption still work."""

    def test_a_paywalled_host_still_needs_an_archive_link(self):
        assert url_needs_archive('https://www.nytimes.com/2024/01/01/x.html') is True

    def test_an_unrelated_host_still_does_not(self):
        assert url_needs_archive('https://example.com/x') is False

    def test_the_nytimes_unlocked_article_exemption_still_applies(self):
        assert url_needs_archive(
            'https://www.nytimes.com/x?unlocked_article_code=1') is False


class TestIsVideoUrlSurvivesAMalformedNetloc:
    """Not a video, as for any path without a video extension. The url comes straight from the submission form."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_is_not_a_video(self, url):
        assert is_video_url(url) is False


class TestIsVideoUrlStillRecognisesVideos:
    """False is also the ordinary answer, so only a real video url shows that the guard is not too wide."""

    @pytest.mark.parametrize('url', [
        'https://example.com/clip.mp4',
        'https://example.com/clip.webm',
        'https://example.com/CLIP.MP4',
    ])
    def test_a_video_extension_is_still_recognised(self, url):
        assert is_video_url(url) is True

    def test_a_non_video_is_still_false(self):
        assert is_video_url('https://example.com/article') is False


class TestMimetypeFromUrlSurvivesAMalformedNetloc:
    """No mimetype, as for an unknown extension. Called while a list of posts is rendered."""

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_netloc_has_no_mimetype(self, url):
        assert mimetype_from_url(url) is None

    def test_a_path_that_reads_as_a_malformed_netloc_has_no_mimetype(self):
        """mimetypes.guess_type parses the path it is given as a url of its own. 'https://tps://[x/a.png' parses, so a
        peer can store it, but its path '//[x/a.png' does not.
        """
        assert mimetype_from_url('https://tps://[x/a.png') is None


class TestMimetypeFromUrlStillGuessesTypes:
    """Known extensions still have their type."""

    def test_a_png_is_still_guessed(self):
        assert mimetype_from_url('https://example.com/a.png') == 'image/png'

    def test_a_query_string_is_still_stripped_first(self):
        assert mimetype_from_url('https://example.com/a.png?v=2') == 'image/png'

    def test_an_unknown_extension_is_still_none(self):
        assert mimetype_from_url('https://example.com/a.unknownext') is None


class TestInboxDomainSurvivesAMalformedNetloc:
    """The url is a remote instance's own `inbox`, so a peer chooses it. The answer is '' and not None, because the
    callers call str methods or a regex on it.
    """

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_inbox_url_yields_no_domain(self, url):
        assert inbox_domain(url) == ''


class TestInboxDomainStillReducesOrdinaryValues:
    """Inbox urls and bare domains still give their host."""

    def test_an_inbox_url_still_reduces_to_its_host(self):
        assert inbox_domain('https://example.com/u/alice/inbox') == 'example.com'

    def test_a_bare_domain_still_passes_through_lower_cased(self):
        assert inbox_domain('Example.COM') == 'example.com'

    def test_a_port_is_still_dropped(self):
        assert inbox_domain('https://example.com:8443/inbox') == 'example.com'

    def test_empty_input_is_still_empty(self):
        assert inbox_domain('') == ''


class TestIsImageUrlSurvivesAMalformedNetloc:
    """is_image_url sends a HEAD first and parses the url only when that gives no content type. The two steps refuse
    different urls: httpx accepts 'http://[abc', which then fails in urlparse, and refuses the other three itself. So
    all four shapes are tried in one test. The HEAD is routed to a ConnectError; 'http://[abc' is the shape that uses
    the route, which `http_mock` requires.
    """

    def test_no_malformed_netloc_is_an_image(self, app, http_mock):
        http_mock.route().mock(side_effect=httpx.ConnectError('no route in tests'))
        for url in MALFORMED:
            assert is_image_url(url) is False, url


class TestIsImageUrlStillRecognisesImages:
    """With the HEAD failing, the extension still decides."""

    @pytest.mark.parametrize('url', [
        'https://example.com/a.png',
        'https://example.com/a.jpg',
        'https://example.com/a.webp',
    ])
    def test_an_image_extension_is_still_recognised(self, url, app, http_mock):
        http_mock.route().mock(side_effect=httpx.ConnectError('no route in tests'))
        assert is_image_url(url) is True

    def test_a_non_image_is_still_false(self, app, http_mock):
        http_mock.route().mock(side_effect=httpx.ConnectError('no route in tests'))
        assert is_image_url('https://example.com/article') is False


class TestAnOutOfRangePortIsNotAffected:
    """urlparse accepts this url and so does reading `.hostname`; only `.port` raises, and none of these helpers reads
    it. These tests would fail if one began to.
    """

    def test_domain_from_url_still_attributes_the_host(self, app, db_session):
        assert domain_from_url(OUT_OF_RANGE_PORT).name == 'example.com'

    def test_remove_tracking_from_link_returns_it_unchanged(self, app):
        assert remove_tracking_from_link(OUT_OF_RANGE_PORT) == OUT_OF_RANGE_PORT

    def test_fixup_url_passes_it_through(self, app):
        with app.test_request_context('/'):
            assert fixup_url(OUT_OF_RANGE_PORT) == (OUT_OF_RANGE_PORT, OUT_OF_RANGE_PORT)

    def test_url_needs_archive_reads_the_host(self):
        assert url_needs_archive('http://www.nytimes.com:99999/x') is True

    def test_is_video_url_reads_the_path(self):
        assert is_video_url('http://example.com:99999/clip.mp4') is True

    def test_mimetype_from_url_reads_the_path(self):
        assert mimetype_from_url('http://example.com:99999/a.png') == 'image/png'

    def test_inbox_domain_reads_the_host(self):
        assert inbox_domain('http://example.com:99999/inbox') == 'example.com'


class TestMimeTypeUsingHeadSurvivesAnInvalidUrl:
    """`httpx.InvalidURL` is neither an `httpx.HTTPError` nor a ValueError, and httpx raises it while it builds the
    request, so it needs an `except` of its own. The answer is '', "no content type", which sends the caller on to the
    extension.
    """

    @pytest.mark.parametrize('url', [
        'https://[::1/mime-probe',            # httpx: Invalid port: ':1'
        'http://[1::2::3]/mime-probe',        # httpx: Invalid IPv6 address
        'http://exa℀mple.com/mime-probe',  # httpx: Invalid IDNA hostname
        'http://[v1.x]/mime-probe',           # httpx refuses this though urlparse accepts it
    ])
    def test_a_url_httpx_refuses_yields_no_content_type(self, url, app):
        """There is no `http_mock` because these urls never reach a transport, and an unused route would fail that
        fixture. The '/mime-probe' path keeps the keys apart from the bare urls used above: mime_type_using_head is
        memoized, and a cached '' would hide a missing guard.
        """
        assert mime_type_using_head(url) == ''


class TestMimeTypeUsingHeadStillReadsContentType:
    """'' is also the answer for a transport failure, so only a successful HEAD shows that the guard is not too wide.
    Each test has its own host because the function is memoized.
    """

    def test_a_successful_head_still_returns_the_content_type(self, app, http_mock):
        http_mock.head('https://mime-ok.example/x').mock(
            return_value=httpx.Response(200, headers={'Content-Type': 'image/png'}))
        assert mime_type_using_head('https://mime-ok.example/x') == 'image/png'

    def test_octet_stream_is_still_flattened_to_empty(self, app, http_mock):
        http_mock.head('https://mime-octet.example/x').mock(
            return_value=httpx.Response(200, headers={'Content-Type': 'application/octet-stream'}))
        assert mime_type_using_head('https://mime-octet.example/x') == ''

    def test_a_transport_error_is_still_empty(self, app, http_mock):
        http_mock.head('https://mime-down.example/x').mock(
            side_effect=httpx.ConnectError('down'))
        assert mime_type_using_head('https://mime-down.example/x') == ''


class TestGetRequestConvertsAnInvalidUrlToHttpError:
    """`get_request` turns every failure into `httpx.HTTPError`, the one its callers catch, and InvalidURL is not one.

    DEBUG is set because `is_invalid_get_request_uri` then answers False at once. Without it the test would need a real
    name lookup to reach httpx.
    """

    @pytest.mark.parametrize('url', [
        'https://[::1/x',
        'http://[1::2::3]',
        'http://exa℀mple.com/',
        'http://[v1.x]/y',
    ])
    def test_a_url_httpx_refuses_raises_the_error_callers_catch(self, url, app, monkeypatch):
        monkeypatch.setitem(app.config, 'DEBUG', True)
        with app.test_request_context('/'):
            with pytest.raises(httpx.HTTPError):
                get_request(url)

    def test_the_raised_error_is_not_an_invalid_url(self, app, monkeypatch):
        monkeypatch.setitem(app.config, 'DEBUG', True)
        with app.test_request_context('/'):
            with pytest.raises(Exception) as caught:
                get_request('https://[::1/x')
        assert not isinstance(caught.value, httpx.InvalidURL)
        assert isinstance(caught.value, httpx.HTTPError)


class TestGetRequestStillFetchesOrdinaryUrls:
    """A good response is still returned, not turned into an error."""

    def test_an_ordinary_url_still_returns_its_response(self, app, http_mock, monkeypatch):
        monkeypatch.setitem(app.config, 'DEBUG', True)
        http_mock.get('https://get-ok.example/x').mock(
            return_value=httpx.Response(200, text='hello'))
        with app.test_request_context('/'):
            response = get_request('https://get-ok.example/x')
        assert response.status_code == 200
        assert response.text == 'hello'


class TestExtractDomainAndActorSurvivesAMalformedNetloc:
    """The url is an actor id that a peer chose. The answer is ('', ''), which is what a string with no host and no path
    gives. An empty host is not a refusal, so `validate_remote_actor` must refuse it itself: see
    TestAMalformedActorUrlDoesNotSkipTheInstanceGate.
    """

    @pytest.mark.parametrize('url', MALFORMED)
    def test_a_malformed_actor_url_yields_no_domain_and_no_actor(self, url):
        assert extract_domain_and_actor(url) == ('', '')


class TestExtractDomainAndActorStillSplitsOrdinaryUrls:
    """Host and last path segment, from an ordinary actor url."""

    def test_an_ordinary_actor_url_still_splits(self):
        assert extract_domain_and_actor('https://example.com/c/news') == \
            ('example.com', 'news')

    def test_a_trailing_slash_is_still_stripped_first(self):
        """WordPress actor ids end in one."""
        assert extract_domain_and_actor('https://example.com/c/news/') == \
            ('example.com', 'news')

    def test_a_port_is_still_part_of_the_netloc(self):
        assert extract_domain_and_actor('https://example.com:8443/u/alice') == \
            ('example.com:8443', 'alice')


class TestInboxDomainAnEmptyHost:
    """A url that parses but has no host has the hostname None. `inbox_domain` answers '' for it, because
    `instance_allowed` strips the result and `instance_banned` matches it against a regex.
    """

    @pytest.mark.parametrize('url', ['https:///x', 'http:///', 'https://'])
    def test_a_url_with_no_host_yields_the_empty_string(self, url):
        assert inbox_domain(url) == ''

    def test_instance_allowed_no_longer_raises_on_a_hostless_url(self, app, db_session):
        assert instance_allowed('https:///x') is False

    @pytest.mark.parametrize('value', MALFORMED + [
        'https:///x', 'http:///', 'https://',
        'https://example.com/inbox', 'Example.COM', '',
    ])
    def test_the_return_is_always_a_string(self, value):
        """The callers need a str for every shape. This asserts the type rather than calling `instance_banned`, which is
        memoized and could answer from an earlier run.
        """
        assert isinstance(inbox_domain(value), str)


# The attack url. It passes three gates at once: it contains 'youtube.com', all that `youtube_can_embed` asks first;
# urlparse refuses it, because the bracket is in the host; and `is_video_hosting_site` matches its prefix, so posts are
# typed as videos and the listing calls `youtube_can_embed`. With the bracket in the path, 'http://[abc/youtube.com', it
# would be typed as a link and never reach the listing's macro.
YOUTUBE_GATE_PASSING_MALFORMED_URL = 'https://youtube.com[abc'


class TestAMalformedUrlIsStorable:
    """The premise of the listing tests below: no helper that runs when a post is created refuses the url or raises on
    it, so a page may find it in an old row.
    """

    def test_every_creation_time_helper_accepts_it(self, app, db_session):
        url = YOUTUBE_GATE_PASSING_MALFORMED_URL
        assert domain_from_url(url, create=True) is None    # so the ban check is skipped
        assert is_video_url(url) is False
        assert mimetype_from_url(url) is None
        with app.test_request_context('/'):
            assert fixup_url(url) == (url, url)

    def test_it_passes_youtube_can_embeds_substring_gate(self):
        assert 'youtube.com' in YOUTUBE_GATE_PASSING_MALFORMED_URL

    def test_production_types_it_as_a_video_of_its_own_accord(self):
        """So the fixture's POST_TYPE_VIDEO is what the app itself would set."""
        assert is_video_hosting_site(YOUTUBE_GATE_PASSING_MALFORMED_URL) is True


@pytest.fixture
def community_with_a_malformed_link_post(db_session):
    """A community with one crafted video post and one ordinary one, and a signed-in viewer. `Site.private_instance`
    defaults to True, so an anonymous GET would be redirected and never reach the template.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('m.example'), 'linkauthor')
    viewer = make_user(None, 'listingviewer', local=True)
    community = make_community('links')

    victim = make_post(community, author, 'https://m.example/p/1', title='a crafted link')
    victim.url = YOUTUBE_GATE_PASSING_MALFORMED_URL
    victim.type = POST_TYPE_VIDEO

    bystander = make_post(community, author, 'https://m.example/p/2', title='an innocent post')
    bystander.url = 'https://www.youtube.com/watch?v=abc123'
    bystander.type = POST_TYPE_VIDEO

    db.session.commit()
    return viewer, community, victim, bystander


def logged_in_client(app, user):
    """A test client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


class TestAMalformedLinkDoesNotBreakTheListing:
    """The post teaser macro calls `Post.youtube_can_embed`, so one crafted url could break every listing that shows it,
    for every reader. This renders the real template through the real route, because tests of the single functions
    cannot show that the page works.
    """

    def test_the_listing_still_renders(self, app, site, community_with_a_malformed_link_post):
        viewer, community, victim, bystander = community_with_a_malformed_link_post

        response = logged_in_client(app, viewer).get(f'/c/{community.name}')

        assert response.status_code == 200, (
            f'a single crafted post url 500s the whole listing '
            f'(got {response.status_code})')

    def test_the_bystanders_post_is_still_listed(self, app, site,
                                                 community_with_a_malformed_link_post):
        viewer, community, victim, bystander = community_with_a_malformed_link_post

        body = logged_in_client(app, viewer).get(
            f'/c/{community.name}').get_data(as_text=True)

        assert f'/post/{bystander.id}' in body

    def test_the_bystanders_youtube_embed_still_renders(self, app, site,
                                                        community_with_a_malformed_link_post):
        """A `youtube_can_embed` that always answered False would pass the two tests above and remove every embed from
        every listing.
        """
        viewer, community, victim, bystander = community_with_a_malformed_link_post

        body = logged_in_client(app, viewer).get(
            f'/c/{community.name}').get_data(as_text=True)

        assert 'youtube.com/embed/abc123' in body


class TestYoutubeHelpersSurviveAMalformedUrl:
    """The three `Post` methods themselves, which the post's own page calls as well. `youtube_can_embed` is False, so no
    embed is shown. The other two answer '', as they do without a url; the templates call them only after
    `youtube_can_embed`, but they are public methods.
    """

    @pytest.mark.parametrize('url', MALFORMED + [YOUTUBE_GATE_PASSING_MALFORMED_URL])
    def test_can_embed_is_false(self, url, app, db_session):
        post = Post(url=url)
        assert post.youtube_can_embed() is False

    @pytest.mark.parametrize('url', MALFORMED + [YOUTUBE_GATE_PASSING_MALFORMED_URL])
    def test_embed_is_empty(self, url, app, db_session):
        post = Post(url=url)
        assert post.youtube_embed() == ''

    @pytest.mark.parametrize('url', MALFORMED + [YOUTUBE_GATE_PASSING_MALFORMED_URL])
    def test_video_id_is_empty(self, url, app, db_session):
        post = Post(url=url)
        assert post.youtube_video_id() == ''


class TestYoutubeHelpersStillEmbedOrdinaryVideos:
    """False and '' are also the answers for any other site, so only real videos show that the guard is not too wide."""

    def test_a_watch_url_still_embeds(self, app, db_session):
        post = Post(url='https://www.youtube.com/watch?v=abc123')
        assert post.youtube_can_embed() is True
        assert post.youtube_embed() == 'abc123?rel=0'
        assert post.youtube_video_id() == 'abc123'

    def test_a_shorts_url_still_embeds(self, app, db_session):
        post = Post(url='https://www.youtube.com/shorts/abc123')
        assert post.youtube_can_embed() is True
        assert post.youtube_embed() == 'abc123?rel=0'
        assert post.youtube_video_id() == 'abc123'

    def test_a_playlist_url_still_embeds(self, app, db_session):
        post = Post(url='https://www.youtube.com/playlist?list=PL1')
        assert post.youtube_can_embed() is True
        assert post.youtube_embed() == 'videoseries?list=PL1'

    def test_a_non_youtube_url_is_still_not_embeddable(self, app, db_session):
        assert Post(url='https://example.com/article').youtube_can_embed() is False


class TestAMalformedActorUrlDoesNotSkipTheInstanceGate:
    """`validate_remote_actor` must refuse an actor url whose host cannot be read. `instance_allowed('')` is True and
    `instance_banned('')` is False, so an empty host passes both lists, and one stray '[' in an actor id would evade its
    instance's ban.

    A webfinger handle has no host for urlparse either, but is a legitimate input: its server is read from after the '@'
    and checked in the same way.
    """

    @pytest.fixture
    def banned_peer(self, db_session):
        """A Site row and a ban on 'banned.example'."""
        from app import db
        from app.models import BannedInstances
        from tests.factories import make_site
        make_site()
        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()

    def test_a_malformed_actor_url_from_a_banned_instance_is_refused(self, app, banned_peer):
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('https://[banned.example/u/x') is False

    def test_a_well_formed_actor_url_from_a_banned_instance_is_still_refused(self, app, banned_peer):
        """The control: the ban itself works, so the test above is about the malformed url."""
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('https://banned.example/u/x') is False

    def test_a_webfinger_handle_is_still_accepted(self, app, banned_peer):
        """Refusing every actor without a url host would reject every handle, which `find_actor_or_create` accepts by
        design.
        """
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('alice@friendly.example') is True

    def test_an_ordinary_actor_url_is_still_accepted(self, app, banned_peer):
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('https://friendly.example/u/alice') is True

    def test_a_webfinger_handle_from_a_banned_instance_is_refused(self, app, banned_peer):
        """No malformed input here: an ordinary handle would pass with an empty host if its server were not read from
        the handle.
        """
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('alice@banned.example') is False

    def test_the_at_prefixed_handle_spelling_is_refused_too(self, app, banned_peer):
        """`normalise_actor_string` strips a leading '@', '!' or '~'."""
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor('@alice@banned.example') is False


class TestHttpxFetchesHostsUrlparseRefuses:
    """Some urls that urlparse refuses are fetched by httpx from a real host. The trigger is the userinfo part: urlparse
    validates it with the host, and httpx splits it off first. So an unreadable url may still name a banned host, and a
    gate that compares two empty hosts proves nothing.

    These tests parse and do not connect. If a new httpx or CPython fails them, check `validate_remote_actor` and the
    host gate of `actor_json_to_model` again rather than relaxing the test.
    """

    UNPARSEABLE_BUT_FETCHABLE = [
        ('https://[@banned.example/u/alice', 'banned.example'),
        ('https://a[b@banned.example/u/alice', 'banned.example'),
        ('https://℀@banned.example/u/alice', 'banned.example'),
        ('https://user:pa[ss@banned.example/u/alice', 'banned.example'),
    ]

    @pytest.mark.parametrize('url,expected_host', UNPARSEABLE_BUT_FETCHABLE)
    def test_urlparse_refuses_the_url(self, url, expected_host):
        from urllib.parse import urlparse
        with pytest.raises(ValueError):
            urlparse(url).hostname

    @pytest.mark.parametrize('url,expected_host', UNPARSEABLE_BUT_FETCHABLE)
    def test_httpx_reads_a_real_host_out_of_the_same_url(self, url, expected_host):
        assert httpx.URL(url).host == expected_host

    @pytest.mark.parametrize('url,expected_host', UNPARSEABLE_BUT_FETCHABLE)
    def test_the_codebases_own_helpers_see_no_host_at_all(self, url, expected_host):
        """Every gate that uses these two helpers would be comparing ''."""
        from app.activitypub.objects import host_of
        assert host_of(url) == ''
        assert extract_domain_and_actor(url) == ('', '')

    @pytest.mark.parametrize('url,expected_host', UNPARSEABLE_BUT_FETCHABLE)
    def test_validate_remote_actor_refuses_them(self, app, db_session, url, expected_host):
        """No ban is seeded on purpose: the refusal is for the unreadable host, not for 'banned.example'."""
        from app.activitypub.actor_lookup import validate_remote_actor
        assert validate_remote_actor(url) is False
