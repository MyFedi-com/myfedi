"""The link an incoming Event is stored with is held to the domain ban, whatever is attached before it.

The check read the first attachment with a url. The Event branch then chose the first Link and stored that, unchecked: a
peer that put a harmless file first got a banned link through."""
import pytest

from app import cache, db
from app.activitypub.util import create_post
from app.models import ActivityPubLog, Domain, Notification, Post
from app.shared.new_content import event_link_from
from tests.factories import make_community_member, make_domain, make_user
from tests.test_inbox_dispatch_announce import _seed_announcing_community

BANNER = {'type': 'Document', 'mediaType': 'image/png', 'url': 'https://pictures.example/banner.png'}
UNSTORABLE = {'type': 'Document', 'url': 'javascript:alert(1)'}
LINK = {'type': 'Link', 'href': 'https://venue.example/tickets'}
MORE_INFO = {'type': 'Link', 'name': 'More info', 'href': 'https://info.example/'}


@pytest.fixture
def received(app, db_session, monkeypatch):
    """received(attachment) -> the post an Event with these attachments is stored as, or None if it is refused."""
    cache.clear()
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    monkeypatch.setattr('app.shared.new_content.opengraph_parse', lambda url: None)
    monkeypatch.setattr('app.shared.new_content.is_video_url', lambda url: False)
    monkeypatch.setattr('app.shared.new_content.is_image_url', lambda url: url.endswith('.png'))
    monkeypatch.setattr('app.shared.new_content.make_image_sizes', lambda *args: None)
    instance, community = _seed_announcing_community()
    author = make_user(instance, 'alice')

    def receive(attachment):
        public = ['https://www.w3.org/ns/activitystreams#Public']
        event = {'id': 'https://peer.example/events/7', 'type': 'Event', 'name': 'A concert', 'content': '<p>Come</p>',
                 'attributedTo': author.ap_profile_id, 'to': public, 'startTime': '2027-03-01T19:00:00Z',
                 'attachment': attachment}
        return create_post(True, community, {'id': 'https://peer.example/activities/create/7', 'type': 'Create',
                                             'actor': author.ap_profile_id, 'to': public, 'object': event}, author)
    receive.community = community
    yield receive
    cache.clear()


def banned(name):
    domain = make_domain(name)
    domain.banned = True
    db.session.commit()


@pytest.mark.parametrize('attachment', [[LINK], [BANNER, LINK], [UNSTORABLE, LINK], [MORE_INFO, LINK]])
def test_an_event_with_a_link_to_a_banned_domain_is_refused(received, attachment):
    banned('venue.example')
    assert received(attachment) is None
    assert Post.query.count() == 0
    assert ActivityPubLog.query.one().exception_message == 'venue.example is blocked by admin'


def test_so_is_one_whose_banner_is_on_a_banned_domain(received):
    banned('pictures.example')
    assert received([BANNER, LINK]) is None
    assert ActivityPubLog.query.one().exception_message == 'pictures.example is blocked by admin'


def test_an_event_belongs_to_its_links_domain_and_keeps_its_banner(received):
    post = received([BANNER, LINK])
    assert (post.url, post.domain.name) == (LINK['href'], 'venue.example')
    assert post.image.source_url == BANNER['url']
    assert {domain.name: domain.post_count for domain in Domain.query}['venue.example'] == 1


def test_the_link_is_kept_after_an_attachment_that_cannot_be_stored(received):
    assert received([UNSTORABLE, LINK]).url == LINK['href']


def test_moderators_hear_of_the_links_domain(received):
    make_domain('venue.example').notify_mods = True
    moderator = make_user(None, 'mod', local=True)
    make_community_member(moderator, received.community, is_moderator=True)
    db.session.commit()
    received([BANNER, LINK])
    told = Notification.query.filter_by(user_id=moderator.id, subtype='post_from_suspicious_domain').one()
    assert told.targets['orig_post_domain'] == 'venue.example'


@pytest.mark.parametrize('attachment, link', [
    (None, None), (LINK, None), ([], None), ([5, 'Link', {}], None), ([BANNER], None), ([MORE_INFO], None),
    ([{'type': 'Link'}, LINK], LINK['href']), ([{'type': 'Link', 'href': 'javascript:alert(1)'}, LINK], None),
    ([BANNER, MORE_INFO, LINK], LINK['href']),
])
def test_the_link_an_event_is_stored_with(attachment, link):
    assert event_link_from({'attachment': attachment}) == link
