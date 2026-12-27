"""An Update that does not change an Event's link must not turn it into a discussion.

`update_post_from_activity` derives the post's type and image again whenever the url changed. An Event without a link
holds None, or '' in old rows, so the comparison must be with what the row holds and not with a fixed "no url" value. If
the two differ, an Update of the start time alone comes back as a discussion with its banner deleted.
"""

import pytest

from app import db
from app.activitypub.util import create_post, update_post_from_activity
from app.constants import POST_TYPE_EVENT, POST_TYPE_LINK
from app.models import File, Post
from app.utils import set_setting
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

# What both Event branches, on Create and on Update, read from the object.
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

AP_ID = 'https://mobilizon.example/events/1'


def _event_object(**extra):
    """The peer's Event object, with `extra` fields over the defaults."""
    return {
        'id': AP_ID,
        'type': 'Event',
        'name': 'A community picnic',
        'content': '<p>Bring a blanket and something to share.</p>',
        'mediaType': 'text/html',
        'attributedTo': 'https://mobilizon.example/users/a',
        'to': ['https://www.w3.org/ns/activitystreams#Public'],
        **EVENT_KEYS,
        **extra,
    }


@pytest.fixture
def federated_event(db_session):
    """An Event stored through the real federated Create path. The Update path reads the Event row and returns early
    without one, so a post built by hand would exercise a different path.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('mobilizon.example'), 'eventauthor')
    community = make_community('eventcomm')
    post = create_post(False, community, {
        'id': 'https://mobilizon.example/activities/create/1',
        'type': 'Create',
        'to': ['https://www.w3.org/ns/activitystreams#Public'],
        'object': _event_object(),
    }, author)
    assert post is not None and post.type == POST_TYPE_EVENT
    return post


def _update(post, seq=1, **object_extra):
    """An Update that corrects the event's start time, plus any `object_extra`."""
    update_post_from_activity(post, {
        'id': f'https://mobilizon.example/activities/update/{seq}',
        'type': 'Update',
        'object': _event_object(startTime='2030-01-01T11:00:00', **object_extra),
    })


def _stored():
    """The post as the database has it."""
    return db.session.query(Post).filter_by(ap_id=AP_ID).one()


def test_an_event_with_a_null_url_keeps_its_type(app, db_session, federated_event):
    federated_event.url = None
    db.session.commit()

    _update(federated_event)

    stored = _stored()
    assert stored.type == POST_TYPE_EVENT, 'the Update retyped the event'
    assert stored.url is None


def test_an_event_with_a_null_url_keeps_the_banner_its_update_supplies(
        app, db_session, federated_event):
    """Deriving the type again also clears the image. The banner has to arrive in the Update, because the Event branch
    clears the image itself when the Update names none.

    `cache_remote_images_locally` is off because `make_image_sizes` would fetch the banner over the network.
    """
    set_setting('cache_remote_images_locally', False)
    banner = 'https://mobilizon.example/banner.png'
    federated_event.url = None
    db.session.commit()

    _update(federated_event, image={'url': banner})

    stored = _stored()
    assert stored.image_id is not None, 'the Update supplied a banner and it was wiped'
    assert db.session.query(File).filter_by(id=stored.image_id).one().source_url == banner


def test_a_legacy_event_holding_the_empty_string_still_keeps_its_type(
        app, db_session, federated_event):
    """Old rows hold '' where new ones hold None. A comparison with a fixed None would corrupt them."""
    federated_event.url = ''
    db.session.commit()

    _update(federated_event)

    stored = _stored()
    assert stored.type == POST_TYPE_EVENT
    assert stored.url == ''


def test_an_event_whose_link_attachment_is_unchanged_keeps_its_type(
        app, db_session, federated_event):
    """An event can carry a url, from its first Link attachment. Sending the same one again is no change."""
    link = 'https://mobilizon.example/tickets'
    federated_event.url = link
    db.session.commit()

    _update(federated_event, attachment=[{'type': 'Link', 'href': link}])

    stored = _stored()
    assert stored.type == POST_TYPE_EVENT
    assert stored.url == link


def test_a_changed_link_attachment_still_retypes_the_event(
        app, db_session, http_mock, federated_event):
    """Records a defect; it is not a requirement. The code that handles a changed url has no case for an Event, so a new
    website link turns it into a link post, while a Create with the same attachment keeps it an Event. The url itself
    must still be stored.
    """
    new_link = 'https://mobilizon.example/new-tickets'
    # is_image_url sends a HEAD before a type is chosen. The opengraph GET after it needs no route: opengraph_parse
    # swallows the failure and returns None.
    http_mock.head(new_link).respond(200, headers={'Content-Type': 'text/html'})
    federated_event.url = 'https://mobilizon.example/tickets'
    db.session.commit()

    _update(federated_event, attachment=[{'type': 'Link', 'href': new_link}])

    stored = _stored()
    assert stored.url == new_link
    assert stored.type == POST_TYPE_LINK, 'see this test name: the retyping is the defect'
