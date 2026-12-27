"""A url that urlparse cannot read is refused where it enters, so it is never stored: by the link and video forms, and
by the federated Create and Update paths. tests/test_urlparse_valueerror_guards.py covers the pages that must survive
rows already stored.

The forms ask `url_is_parseable`; the federated paths ask `url_is_storable`, which includes it. The check has to come
before the domain lookup, because `domain_from_url(create=False)` answers None both for an unparseable url and for one
with no Domain row yet.

A form refuses the submission. Federation drops only the url, so that a peer cannot make us lose its content: a Create
stores None, and an Update keeps the post's url when an attachment's is refused, or stores None for a link in the body.
None and not '', because `post_to_page` would federate '' as an empty Link.
"""

import re
from urllib.parse import urlparse

import httpx

import pytest
from flask import g, request
from werkzeug.datastructures import MultiDict

from app import db
from app.activitypub.util import create_post, update_post_from_activity
from app.community.forms import CreateLinkForm, CreateVideoForm
from app.constants import POST_TYPE_LINK
from app.models import Domain, File, Post, Site
from app.utils import is_video_hosting_site
from app.url_checks import url_is_parseable
from tests.factories import make_community, make_domain, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

CRAFTED = 'https://youtube.com[abc'

PARSE_ERROR = 'could not be understood'

# Real urls that a too-strict check would trip over, each in a different part.
LEGITIMATE_URLS = [
    'https://example.com/article',                       # the ordinary case
    'https://example.com:8443/article',                  # explicit port
    'http://192.0.2.1:8080/probe',                       # IPv4 literal with a port
    'https://reader:hunter2@example.com/article',        # userinfo
    'https://user@example.com/article',                  # userinfo, no password
    'https://exämple.com/artikel',                  # IDN, unicode host
    'https://xn--exmple-cua.com/artikel',                # the same host, punycode
    'https://example.com/caf%C3%A9?q=a%20b#frag',        # percent-encoding, query, fragment
    'https://[2001:db8::1]:8443/article',                # well-formed IPv6 literal
    'https://example.com/a+b/c;d,e=f',                   # sub-delims in the path
]


def link_form():
    """A validated CreateLinkForm that reads link_url from the enclosing request's form data. Only link_url's errors
    count: the other fields are empty. g.site is set by hand because before_request does not run for a bare
    test_request_context.
    """
    g.site = db.session.get(Site, 1)
    form = CreateLinkForm()
    form.communities.choices = []
    form.language_id.choices = []
    form.validate()
    return form


# What a submission must carry to pass CreatePostForm.validate(). It needs no database rows, because a SelectField only
# compares the value with its `choices`.
BASE_SUBMISSION = {
    'communities': '1',
    'title': 'An entirely ordinary post title',
    'language_id': '1',
    # get_timezones() drops every zone without a '/', so 'UTC' is not a choice.
    'timezone': 'Europe/London',
    'repeat': 'none',
}


def video_form():
    """As link_form, for CreateVideoForm's video_url, but on a complete submission: `CreateVideoForm.validate` looks at
    video_url only after the other fields have passed. `request.form` is immutable, so the base fields are merged in as
    explicit formdata.
    """
    g.site = db.session.get(Site, 1)
    form = CreateVideoForm(formdata=MultiDict({**BASE_SUBMISSION, **request.form.to_dict()}))
    form.communities.choices = [(1, 'a community')]
    form.language_id.choices = [(1, 'English')]
    form.validate()
    return form


def errors_on(field):
    return [str(e) for e in field.errors]


class TestTheCraftedUrlReallyDoesClearEveryGate:
    """The premise of the refusal tests: urlparse refuses CRAFTED, but every other gate passes it and types it as a
    video, so it would reach the video render path. A bracket in the path instead, 'http://[abc/youtube.com', would be
    typed as a link and prove less.
    """

    def test_urlparse_refuses_it(self):
        with pytest.raises(ValueError):
            urlparse(CRAFTED)

    def test_the_substring_gate_that_guards_the_render_path_passes_it(self):
        """The render path asks only whether the text appears anywhere in the url."""
        assert 'youtube.com' in CRAFTED

    def test_the_regexp_validator_on_the_form_field_passes_it(self):
        """The same pattern as the Regexp validator on link_url and video_url."""
        assert re.match(r'^https?://', CRAFTED)

    def test_it_types_as_a_video_on_its_own(self):
        assert is_video_hosting_site(CRAFTED) is True

    def test_url_is_parseable_says_no(self):
        assert url_is_parseable(CRAFTED) is False


class TestTheFormRefusesAnUnparseableUrl:
    """The link form's own message, and nothing left behind."""

    def test_a_crafted_link_url_is_rejected(self, app, db_session):
        with app.test_request_context('/', method='POST', data={'link_url': CRAFTED}):
            form = link_form()
        assert any(PARSE_ERROR in e for e in errors_on(form.link_url)), \
            f'expected a parse error on link_url, got {errors_on(form.link_url)}'

    def test_the_message_does_not_leak_a_python_exception(self, app, db_session):
        with app.test_request_context('/', method='POST', data={'link_url': CRAFTED}):
            form = link_form()
        joined = ' '.join(errors_on(form.link_url))
        # The refusal first, or the next line would pass on a form that gave no message at all.
        assert PARSE_ERROR in joined
        assert 'ValueError' not in joined and 'IPv6' not in joined and 'urlparse' not in joined

    def test_no_domain_row_is_created_for_it(self, app, db_session):
        with app.test_request_context('/', method='POST', data={'link_url': CRAFTED}):
            link_form()
        assert db.session.query(Domain).count() == 0


# There is no test of the submit route here: the route creates a post only when the form validates, so the form tests
# carry the case.


class TestOrdinaryUrlsAreStillAccepted:
    """A check that refused everything would pass every refusal test in this file."""

    @pytest.mark.parametrize('url', LEGITIMATE_URLS)
    def test_a_legitimate_link_url_raises_no_parse_error(self, url, app, db_session):
        with app.test_request_context('/', method='POST', data={'link_url': url}):
            form = link_form()
        assert not any(PARSE_ERROR in e for e in errors_on(form.link_url)), \
            f'{url!r} was wrongly reported unparseable: {errors_on(form.link_url)}'

    @pytest.mark.parametrize('url', LEGITIMATE_URLS)
    def test_a_legitimate_video_url_raises_no_parse_error(self, url, app, db_session):
        with app.test_request_context('/', method='POST', data={'video_url': url}):
            form = video_form()
        assert not any(PARSE_ERROR in e for e in errors_on(form.video_url)), \
            f'{url!r} was wrongly reported unparseable: {errors_on(form.video_url)}'

    @pytest.mark.parametrize('url', LEGITIMATE_URLS)
    def test_url_is_parseable_accepts_it(self, url):
        assert url_is_parseable(url) is True

    def test_an_empty_field_is_not_reported_unparseable(self, app, db_session):
        """DataRequired and Regexp answer for a blank field; a second error would only confuse."""
        with app.test_request_context('/', method='POST', data={'link_url': ''}):
            form = link_form()
        assert not any(PARSE_ERROR in e for e in errors_on(form.link_url))


class TestVideoUrlIsCheckedToo:
    """The video form's check, which lives in `CreateVideoForm.validate`."""

    def test_a_crafted_video_url_is_rejected(self, app, db_session):
        with app.test_request_context('/', method='POST', data={'video_url': CRAFTED}):
            form = video_form()
        assert any(PARSE_ERROR in e for e in errors_on(form.video_url)), \
            f'expected a parse error on video_url, got {errors_on(form.video_url)}'

    def test_the_form_as_a_whole_reports_invalid(self, app, db_session):
        with app.test_request_context('/', method='POST', data={'video_url': CRAFTED}):
            g.site = db.session.get(Site, 1)
            form = CreateVideoForm(
                formdata=MultiDict({**BASE_SUBMISSION, 'video_url': CRAFTED}))
            form.communities.choices = [(1, 'a community')]
            form.language_id.choices = [(1, 'English')]
            assert form.validate() is False


class TestABannedDomainIsStillRejected:
    """The ban check comes after the parse check and must still run."""

    def test_a_banned_domain_link_is_still_refused(self, app, db_session):
        domain = make_domain('bannedingress.example')
        domain.banned = True
        db.session.commit()
        url = 'https://bannedingress.example/article'
        with app.test_request_context('/', method='POST', data={'link_url': url}):
            form = link_form()
        assert any('are not allowed' in e for e in errors_on(form.link_url)), \
            f'expected a banned-domain error, got {errors_on(form.link_url)}'

    def test_the_banned_domain_message_still_names_the_domain(self, app, db_session):
        domain = make_domain('bannedingress.example')
        domain.banned = True
        db.session.commit()
        url = 'https://bannedingress.example/article'
        with app.test_request_context('/', method='POST', data={'link_url': url}):
            form = link_form()
        assert any('bannedingress.example' in e for e in errors_on(form.link_url))

    def test_a_banned_domain_video_is_still_refused(self, app, db_session):
        domain = make_domain('bannedingress.example')
        domain.banned = True
        db.session.commit()
        url = 'https://bannedingress.example/watch'
        with app.test_request_context('/', method='POST', data={'video_url': url}):
            form = video_form()
        assert any('are not allowed' in e for e in errors_on(form.video_url)), \
            f'expected a banned-domain error, got {errors_on(form.video_url)}'

    def test_an_unbanned_domain_link_is_still_accepted(self, app, db_session):
        """A Domain row that exists and is not banned must pass."""
        make_domain('okingress.example')
        url = 'https://okingress.example/article'
        with app.test_request_context('/', method='POST', data={'link_url': url}):
            form = link_form()
        assert errors_on(form.link_url) == []


@pytest.fixture
def federated_post(db_session):
    """A remote post with no url, ready to receive an Update."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('ingress.example'), 'ingressauthor')
    community = make_community('ingressfed')
    post = make_post(community, author, 'https://ingress.example/notes/1', title='a post')
    assert post.url is None
    return post


class TestFederationStoresNoUrlRatherThanRaising:
    """A peer's Update whose attachment url will not parse: the url is dropped and the rest of the Update is kept."""

    def test_an_unparseable_attachment_url_does_not_raise_and_stores_no_url(
            self, app, db_session, federated_post):
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/1',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Note',
                'name': 'a post',
                'content': '<p>body</p>',
                'mediaType': 'text/html',
                'attachment': [{'type': 'Link', 'href': CRAFTED}],
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.url is None

    def test_the_post_itself_survives_the_update(
            self, app, db_session, federated_post):
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/2',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Note',
                'name': 'a retitled post',
                'content': '<p>the new body</p>',
                'mediaType': 'text/html',
                'attachment': [{'type': 'Link', 'href': CRAFTED}],
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.title == 'a retitled post'
        assert 'the new body' in stored.body_html

    def test_an_ordinary_attachment_url_is_still_stored(
            self, app, db_session, http_mock, federated_post):
        """An explicit port is the shape that a naive check of the host would refuse. The HEAD is is_image_url's. The
        path is unique to this test because mime_type_using_head is memoized and would otherwise answer from another
        test's request.
        """
        url = 'https://example.com:8443/ingress-attachment'
        http_mock.head(url).respond(200, headers={'Content-Type': 'text/html'})
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/3',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Note',
                'name': 'a post',
                'content': '<p>body</p>',
                'mediaType': 'text/html',
                'attachment': [{'type': 'Link', 'href': url}],
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.url == url


class TestFederationDoesNotStoreAnUnparseableMicroblogLink:
    """The other write of a peer's url in update_post_from_activity, `post.url = link` in the microblog branch, where
    `link` is the href of an anchor in the post's content.

    The object type is 'Video' on purpose: it returns before the Links section, which overwrites post.url for a Note.
    For a Note the write still matters, because the Links section reads the value first; the last test covers that.
    """

    def test_a_microblog_link_that_will_not_parse_is_not_stored(
            self, app, db_session, federated_post):
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/4',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Video',
                'content': f'<h1><a href="{CRAFTED}">A crafted microblog headline</a></h1>',
                'mediaType': 'text/html',
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.url is None

    def test_an_ordinary_microblog_link_is_still_stored(
            self, app, db_session, federated_post):
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/5',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Video',
                'content': '<h1><a href="https://example.com/story">An ordinary headline</a></h1>',
                'mediaType': 'text/html',
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.url == 'https://example.com/story'

    def test_the_write_is_read_by_the_links_section_before_it_is_overwritten(
            self, app, db_session, federated_post):
        """A nameless Note with an unparseable link, sent to a post that already has a url and an image. The microblog
        write stores None, so the Links section sees no change of url and keeps the post's type and image. Without the
        write it would see the previous url change to None, retype the post as an article and delete its image. Type and
        image are asserted because the url ends as None either way.
        """
        image = File(source_url='https://ingress.example/pic.png', file_name='pic.png')
        db.session.add(image)
        db.session.commit()
        federated_post.url = 'https://ingress.example/previous'
        federated_post.type = POST_TYPE_LINK
        federated_post.image_id = image.id
        db.session.commit()

        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/6',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Note',
                'content': f'<h1><a href="{CRAFTED}">A crafted microblog headline</a></h1>',
                'mediaType': 'text/html',
            },
        })
        stored = db.session.query(Post).filter_by(ap_id='https://ingress.example/notes/1').one()
        assert stored.url is None
        assert stored.type == POST_TYPE_LINK
        assert stored.image_id == image.id
        assert db.session.query(File).filter_by(id=image.id).count() == 1


HOSTLESS = 'https:///x'

# The keys that new_post()'s Event branch reads unconditionally.
EVENT_KEYS = {
    'startTime': '2030-01-01T10:00:00',
    'endTime': '2030-01-01T12:00:00',
    'timezone': 'Europe/London',
    'maximumAttendeeCapacity': 50,
    'participantCount': 0,
    'onlineLink': '',
    'joinMode': 'free',
    'externalParticipationUrl': '',
    'anonymousParticipation': False,
    'isOnline': False,
    'buyTicketsLink': '',
    'feeCurrency': 'GBP',
    'feeAmount': 0,
    'location': {'type': 'Place', 'name': 'somewhere'},
}


@pytest.fixture
def federated_create(db_session):
    """An author and a community for a federated Create. The Site row comes from the module's `site` mark; new_post()
    needs it for blocked_phrases().
    """
    author = make_user(make_instance('create.example'), 'createauthor')
    community = make_community('createcomm')
    return author, community


def create_activity(obj_extra, seq=1):
    """A Create wrapping a public Note. It has a title, which keeps it off the microblog branch."""
    return {
        'id': f'https://create.example/users/a/statuses/{seq}/activity',
        'type': 'Create',
        'to': ['https://www.w3.org/ns/activitystreams#Public'],
        'object': {
            'id': f'https://create.example/users/a/statuses/{seq}',
            'type': 'Note',
            'name': 'An entirely ordinary title',
            'content': '<p>hello world, at some length so a title can be derived</p>',
            'attributedTo': 'https://create.example/users/a',
            'to': ['https://www.w3.org/ns/activitystreams#Public'],
            **obj_extra,
        },
    }


class TestTheFederatedCreatePathRefusesAnUnparseableUrl:
    """`new_post()`, the Create twin of update_post_from_activity. `domain_from_url` answers None for such a url, so a
    missing check would lose the peer's whole post to an AttributeError.
    """

    def test_an_unparseable_attachment_href_does_not_raise(self, app, db_session, federated_create):
        author, community = federated_create
        post = create_post(False, community,
                           create_activity({'attachment': [{'type': 'Link', 'href': CRAFTED}]}),
                           author)
        assert post is not None
        assert post.url is None

    def test_the_post_is_stored_with_no_url(self, app, db_session, federated_create):
        author, community = federated_create
        create_post(False, community,
                    create_activity({'attachment': [{'type': 'Link', 'href': CRAFTED}]}, seq=2),
                    author)
        stored = db.session.query(Post).filter_by(
            ap_id='https://create.example/users/a/statuses/2').one()
        assert stored.url is None
        assert stored.title == 'An entirely ordinary title'

    def test_an_ordinary_attachment_href_is_still_stored(self, app, db_session, http_mock,
                                                         federated_create):
        """The HEAD is is_image_url's. The path is unique to this test because mime_type_using_head is memoized."""
        author, community = federated_create
        url = 'https://example.com:8443/create-attachment'
        http_mock.head(url).respond(200, headers={'Content-Type': 'text/html'})
        create_post(False, community,
                    create_activity({'attachment': [{'type': 'Link', 'href': url}]}, seq=3),
                    author)
        stored = db.session.query(Post).filter_by(
            ap_id='https://create.example/users/a/statuses/3').one()
        assert stored.url == url


class TestADomainThatCannotBeResolvedIsNotDereferenced:
    """'https:///x' parses but has no host, so url_is_parseable accepts it and `domain_from_url` still answers None. The
    code after the lookup must not assume a Domain.
    """

    def test_a_hostless_attachment_href_does_not_crash_the_create_path(
            self, app, db_session, http_mock, federated_create):
        """`url_is_storable` refuses a hostless http(s) url, so no HEAD is sent for it and the post arrives with no url.
        """
        author, community = federated_create
        post = create_post(False, community,
                           create_activity({'attachment': [{'type': 'Link', 'href': HOSTLESS}]},
                                           seq=4),
                           author)
        assert post is not None

    def test_a_hostless_attachment_href_does_not_crash_the_update_path(
            self, app, db_session, http_mock, federated_post):
        url_before = federated_post.url
        update_post_from_activity(federated_post, {
            'id': 'https://ingress.example/activities/update/9',
            'object': {
                'id': federated_post.ap_id,
                'type': 'Note',
                'name': 'a post',
                'content': '<p>body</p>',
                'mediaType': 'text/html',
                'attachment': [{'type': 'Link', 'href': HOSTLESS}],
            },
        })
        stored = db.session.query(Post).filter_by(
            ap_id='https://ingress.example/notes/1').one()
        assert stored.title == 'a post'
        assert stored.url == url_before


class TestFederatedEventUrlsAreCheckedToo:
    """An Event's link is taken in a branch of its own in `new_post()`, so it needs its own check."""

    def test_an_unparseable_event_link_is_not_stored(self, app, db_session, federated_create):
        author, community = federated_create
        create_post(False, community,
                    create_activity({'type': 'Event',
                                     'attachment': [{'type': 'Link', 'href': CRAFTED}],
                                     **EVENT_KEYS}, seq=5),
                    author)
        stored = db.session.query(Post).filter_by(
            ap_id='https://create.example/users/a/statuses/5').one()
        # None and not '': post_to_page would federate '' as an empty link. See
        # tests/test_federated_event_url_sentinel.py.
        assert stored.url is None

    def test_an_ordinary_event_link_is_still_stored(self, app, db_session, http_mock,
                                                    federated_create):
        author, community = federated_create
        url = 'https://example.com:8443/event-link'
        http_mock.head(url).respond(200, headers={'Content-Type': 'text/html'})
        create_post(False, community,
                    create_activity({'type': 'Event',
                                     'attachment': [{'type': 'Link', 'href': url}],
                                     **EVENT_KEYS}, seq=6),
                    author)
        stored = db.session.query(Post).filter_by(
            ap_id='https://create.example/users/a/statuses/6').one()
        assert stored.url == url


class TestUrlIsParseableChecksTheLoweredFormToo:
    """`domain_from_url` parses `url.lower()`. A url that parsed raw but not lowered would be stored and skip the
    banned-domain check, so `url_is_parseable` tries both.

    The sweep shows that the second check costs nothing: raw and lowered verdicts agree for every case-changing
    codepoint in three positions of the host. A new CPython that changed this would fail here and name the codepoint.
    """

    @pytest.mark.parametrize('url', LEGITIMATE_URLS)
    def test_no_legitimate_url_is_lost_to_the_extra_check(self, url):
        assert url_is_parseable(url) is True
        assert url_is_parseable(url.upper()) is True

    def test_raw_and_lowered_agree_for_every_case_changing_codepoint(self):
        templates = ('https://a{0}b.example/x', 'https://{0}.example/x', 'https://ex.{0}/x')
        divergent = []
        checked = 0
        for cp in range(0x110000):
            ch = chr(cp)
            if ch.lower() == ch:
                continue
            for template in templates:
                candidate = template.format(ch)
                checked += 1
                if _parses(candidate) != _parses(candidate.lower()):
                    divergent.append((hex(cp), template))
        assert checked > 4000, f'the sweep degenerated: only {checked} shapes checked'
        assert divergent == [], f'raw/lowered divergence found: {divergent[:10]}'


def _parses(url):
    try:
        urlparse(url)
    except ValueError:
        return False
    return True
