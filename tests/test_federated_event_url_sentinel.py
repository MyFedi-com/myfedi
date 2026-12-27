"""An Event without a usable link is stored with the url None, never ''. `post_to_page` federates a Link attachment for
any Event whose url is not None, so an empty string would tell peers of a link that is not there.
"""

import pytest

from app import db
from app.activitypub.util import create_post, post_to_page
from app.constants import POST_TYPE_EVENT
from app.models import Post
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

# What new_post()'s Event branch reads from the object.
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

# urlparse raises on this: the IPv6 bracket is unbalanced.
UNPARSEABLE = 'https://[/evil'


@pytest.fixture
def event_ingester(db_session):
    """Returns `ingest(seq, **object_extra)`, which stores a peer's Event through the real Create path, with its author
    and community.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('mobilizon.example'), 'sentinelauthor')
    community = make_community('sentinelcomm')

    def ingest(seq, **object_extra):
        post = create_post(False, community, {
            'id': f'https://mobilizon.example/activities/create/{seq}',
            'type': 'Create',
            'to': ['https://www.w3.org/ns/activitystreams#Public'],
            'object': {
                'id': f'https://mobilizon.example/events/{seq}',
                'type': 'Event',
                'name': 'A community picnic',
                'content': '<p>Bring a blanket and something to share.</p>',
                'mediaType': 'text/html',
                'attributedTo': author.ap_public_url,
                'to': ['https://www.w3.org/ns/activitystreams#Public'],
                **EVENT_KEYS,
                **object_extra,
            },
        }, author)
        assert post is not None and post.type == POST_TYPE_EVENT
        return db.session.query(Post).filter_by(
            ap_id=f'https://mobilizon.example/events/{seq}').one()

    return ingest, author, community


def test_an_ingested_event_with_no_link_attachment_stores_none(app, db_session, event_ingester):
    """Compared with a post that never had a url, so it is the column's own no-url value that is expected."""
    ingest, author, community = event_ingester
    never_had_one = make_post(community, author, 'https://mobilizon.example/notes/x',
                              title='no url here')
    assert never_had_one.url is None

    stored = ingest(1)

    assert stored.url is never_had_one.url


def test_an_ingested_event_with_an_unparseable_link_stores_none(app, db_session, event_ingester):
    """A link that cannot be parsed counts as none."""
    stored = event_ingester[0](2, attachment=[{'type': 'Link', 'href': UNPARSEABLE}])

    assert stored.url is None
    assert stored.type == POST_TYPE_EVENT


def test_an_event_with_no_url_federates_no_attachment(app, db_session, event_ingester):
    stored = event_ingester[0](3)

    assert post_to_page(stored)['attachment'] == []


def test_an_event_that_has_a_link_still_federates_it(app, db_session, http_mock, event_ingester):
    """The control: storing None for every event would pass the tests above and stop federating real links. The HEAD is
    is_image_url's.
    """
    link = 'https://tickets.example/picnic'
    http_mock.head(link).respond(200, headers={'Content-Type': 'text/html'})

    stored = event_ingester[0](4, attachment=[{'type': 'Link', 'href': link}])

    assert stored.url == link
    assert post_to_page(stored)['attachment'] == [{'href': link, 'type': 'Link'}]
