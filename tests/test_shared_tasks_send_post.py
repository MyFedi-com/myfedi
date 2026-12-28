"""`send_post` and `move_object`, which tell other servers about a new, edited or moved post, and the tasks `make_post`,
`edit_post` and `move_post` that call them.

A community of ours sends Announces to the instances that follow it. For a remote community, the author's Create goes to
its inbox. Then mentioned users and the author's followers get a copy rewritten as a Note (a poll stays a Question),
which Mastodon understands better.

Most tests read the request that was sent. Those that expect no delivery mostly count the `ActivityPubLog` rows, because
every attempt writes one, even an attempt that fails.

Three branches in `app/shared/tasks/pages.py` are marked `pragma: no branch` because `send_post` can never take the
other way. It returns early for a `local_only` community and never rebinds `community`, so both later `if not
community.local_only` checks are always true. It always gives `page` a `name`, and only the `if 'name' in page` block
removes it.
"""

import json
import socket
from types import SimpleNamespace

import pytest

from app import db
from app.constants import (
    COMMUNITY_KIND_MICROBLOGS, VISIBILITY_FOLLOWERS, NOTIF_MENTION, POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_IMAGE,
    POST_TYPE_GALLERY, POST_TYPE_LINK, POST_TYPE_POLL, POST_TYPE_VIDEO,
)
from app.activitypub.signature import default_context
from app.models import (
    ActivityPubLog, BannedInstances, CommunityBan, Event, File, Instance,
    Language, Notification, Poll, PollChoice, User, UserFollower,
)
from app.shared.tasks.pages import edit_post, make_post as make_post_task, move_object, move_post, send_post
from tests.factories import (
    make_community, make_community_member, make_instance, make_instance_block,
    make_post, make_user,
)


def _seed(body=None, post_type=POST_TYPE_ARTICLE, url=None, local_community=True,
          with_keys=False):
    """A local author, a community and a post, all committed.

    The local instance is created first because `make_community` hardcodes `instance_id=1`. `local_community=False` sets
    `ap_profile_id` as well as `ap_id`: with `ap_id` alone, `Community.is_local()` stays true. Signing needs
    `with_keys=True`, which is off by default because making keys is slow.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'author', local=True, with_keys=with_keys)
    user.microblog_feed = 'community'   # their followers are sent their community posts (app.microblog_feed)
    community = make_community('c1')
    post = make_post(community, user, ap_id='https://test.piefed.local/post/1')
    post.type = post_type
    post.body = body
    post.url = url
    if not local_community:
        community.ap_id = 'c1@peer.example'
        community.ap_profile_id = 'https://peer.example/c/c1'
        community.ap_public_url = 'https://peer.example/c/c1'
        community.ap_followers_url = 'https://peer.example/c/c1/followers'
        community.ap_domain = 'peer.example'
    db.session.commit()
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post)


def _peer(domain='peer.example', software='lemmy'):
    """A remote Instance. Call it after `_seed()`, which needs instance id 1."""
    return make_instance(domain, software=software)


def _send(post, edit=False):
    return send_post(post.id, edit=edit, session=db.session)


PEER_INBOX = 'https://peer.example/c/c1/inbox'

_REAL_GETADDRINFO = socket.getaddrinfo

# Any public address will do.
_EXAMPLE_TLD_ADDRESS = '93.184.216.34'


def _getaddrinfo_without_the_network(host, *args, **kwargs):
    """`socket.getaddrinfo`, answering for `.example` hosts without a resolver."""
    if isinstance(host, str) and (host == 'example' or host.endswith('.example')):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '',
                 (_EXAMPLE_TLD_ADDRESS, 0))]
    return _REAL_GETADDRINFO(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def _peer_example_resolves_without_a_resolver(monkeypatch):
    """Keep signing off the machine's DNS resolver. Signing resolves the inbox host, and a resolver that answers unknown
    names with a wildcard address would make these tests fail.
    """
    monkeypatch.setattr(socket, 'getaddrinfo', _getaddrinfo_without_the_network)


def _remote_inbox(s, http_mock, inbox=PEER_INBOX):
    """Give the community a remote instance and an inbox, and return the route its activities arrive at. It needs
    `_seed(local_community=False, with_keys=True)`.

    The tests read the request rather than record the call, because `send_post` goes on changing the same objects after
    this delivery.
    """
    s.community.instance_id = _peer().id
    s.community.ap_inbox_url = inbox
    db.session.commit()
    return http_mock.post(inbox).respond(200, json={})


def _sent_activity(route, index=-1):
    """The JSON body of the request `route` captured, by default the most recent."""
    return json.loads(route.calls[index].request.content)


def test_a_body_with_no_mentions_skips_the_scanner_entirely(db_session):
    s = _seed(body=None)
    _send(s.post)

    assert Notification.query.count() == 0


def test_a_local_mention_resolves_and_is_notified(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    assert len({s.user.id, mentioned.id}) == 2

    _send(s.post)

    notifications = Notification.query.filter_by(user_id=mentioned.id).all()
    assert len(notifications) == 1
    assert notifications[0].notif_type == NOTIF_MENTION
    assert notifications[0].subtype == 'post_mention'


def test_an_author_mentioning_themselves_is_not_notified(db_session):
    s = _seed(body='hello @author@test.piefed.local')
    _send(s.post)

    assert Notification.query.count() == 0


def test_a_banned_remote_host_mention_is_skipped_via_the_remote_except(db_session):
    """A lookup that fails must not stop the post."""
    s = _seed()
    db.session.add(BannedInstances(domain='peer.example', reason='test'))
    db.session.commit()
    s.post.body = 'hello @someone@peer.example'
    db.session.commit()

    _send(s.post)

    assert Notification.query.count() == 0


def test_the_same_local_user_mentioned_twice_is_added_once(db_session):
    s = _seed(body='@mentioned@test.piefed.local and again @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    assert mentioned.ap_id is None

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1


def test_two_different_local_users_are_both_added(db_session):
    s = _seed(body='@alpha@test.piefed.local and @beta@test.piefed.local')
    alpha = make_user(s.instance, 'alpha', local=True)
    beta = make_user(s.instance, 'beta', local=True)
    assert len({s.user.id, alpha.id, beta.id}) == 3

    _send(s.post)

    assert Notification.query.filter_by(user_id=alpha.id).count() == 1
    assert Notification.query.filter_by(user_id=beta.id).count() == 1


def test_a_remote_recipient_gets_no_local_notification(db_session):
    s = _seed()
    peer = _peer()
    s.post.body = 'hello @remoteuser@peer.example'
    db.session.commit()
    remote = make_user(peer, 'remoteuser', local=False)

    _send(s.post)

    assert Notification.query.filter_by(user_id=remote.id).count() == 0


def test_an_edit_reuses_the_existing_mention_notification(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)

    _send(s.post, edit=False)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1

    _send(s.post, edit=True)
    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1


def test_an_edit_with_no_prior_notification_creates_one(db_session):
    """Without this, an edit that never notified anyone would pass."""
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)

    _send(s.post, edit=True)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1


def test_the_mention_notification_carries_its_targets_and_bumps_the_unread_count(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local')
    mentioned = make_user(s.instance, 'mentioned', local=True)
    before = mentioned.unread_notifications
    assert s.user.ap_id is None

    _send(s.post)

    notification = Notification.query.filter_by(user_id=mentioned.id).one()
    assert notification.targets['gen'] == '0'
    assert notification.targets['post_id'] == s.post.id
    assert notification.targets['author_user_name'] == 'author'
    db.session.expire(mentioned)
    assert mentioned.unread_notifications == before + 1


def test_the_mention_notification_uses_ap_id_when_the_author_has_one(db_session):
    """A remote author is recorded by address, not by bare name."""
    s = _seed(body='hello @mentioned@test.piefed.local')
    s.user.ap_id = 'author@peer.example'
    db.session.commit()
    mentioned = make_user(s.instance, 'mentioned', local=True)

    _send(s.post)

    notification = Notification.query.filter_by(user_id=mentioned.id).one()
    assert notification.targets['author_user_name'] == 'author@peer.example'


def test_a_dormant_community_instance_stops_before_the_builder(db_session):
    """The notification shows that `send_post` ran: it is written before this check. The community has a follower
    elsewhere, and a send to it would store a log row even though its inbox has no route.
    """
    s = _seed(body='hello @mentioned@test.piefed.local', with_keys=True)
    _community_follower(s)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    s.instance.dormant = True
    db.session.commit()

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1
    assert ActivityPubLog.query.count() == 0


def test_a_gone_forever_instance_also_stops(db_session):
    """`dormant` and `gone_forever` each take an instance offline, so each has its own test."""
    s = _seed(body='hello @mentioned@test.piefed.local', with_keys=True)
    _community_follower(s)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    s.instance.gone_forever = True
    db.session.commit()

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1
    assert ActivityPubLog.query.count() == 0


@pytest.mark.parametrize('flag', ['local_only', 'private'])
def test_a_local_only_or_private_community_stops_before_the_builder(db_session, flag):
    s = _seed(body='hello @mentioned@test.piefed.local', with_keys=True)
    _community_follower(s)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    setattr(s.community, flag, True)
    make_community_member(mentioned, s.community)   # a private community's posts are told to its members only

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1
    assert ActivityPubLog.query.count() == 0


def test_a_banned_author_stops_before_the_builder(db_session):
    s = _seed(body='hello @mentioned@test.piefed.local', with_keys=True)
    _community_follower(s)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    db.session.add(CommunityBan(user_id=s.user.id, community_id=s.community.id))
    db.session.commit()

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1
    assert ActivityPubLog.query.count() == 0


def test_a_remote_community_on_a_blocked_instance_stops(db_session):
    """The check of `is_local()` guards the seed: with a local community, this block would not be looked at. The
    community has no inbox, but trying to send to it would still write a log row.
    """
    s = _seed(body='hello @mentioned@test.piefed.local', local_community=False)
    assert s.community.is_local() is False
    mentioned = make_user(s.instance, 'mentioned', local=True)
    peer = _peer()
    s.community.instance_id = peer.id
    db.session.commit()
    make_instance_block(s.user, peer)

    _send(s.post)

    assert Notification.query.filter_by(user_id=mentioned.id).count() == 1
    assert ActivityPubLog.query.count() == 0


def _attach_image(post, **columns):
    """Give `post` an image that has only the given columns."""
    f = File(**columns)
    db.session.add(f)
    db.session.commit()
    post.image_id = f.id
    db.session.commit()
    return f


def _image_of(route):
    """The `image` of the post that was sent."""
    return _sent_activity(route)['object']['image']


def test_the_image_url_prefers_the_source_url(db_session, http_mock):
    """The other two are set as well, so the order matters."""
    s = _seed(post_type=POST_TYPE_LINK, url='https://example.com/a',
              local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url='https://example.com/pic.png',
                  file_path='app/static/posts/x.png',
                  thumbnail_path='app/static/posts/x_thumb.png')

    _send(s.post)

    assert _image_of(route) == {'type': 'Image',
                                'url': 'https://example.com/pic.png'}


def test_the_image_url_falls_back_to_the_file_path(db_session, http_mock):
    """The stored path is turned into an address."""
    s = _seed(post_type=POST_TYPE_LINK, url='https://example.com/a',
              local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url=None, file_path='app/static/posts/x.png')

    _send(s.post)

    assert _image_of(route) == {
        'type': 'Image',
        'url': 'https://test.piefed.local/static/posts/x.png'}


def test_the_image_url_falls_back_to_the_thumbnail_path(db_session, http_mock):
    s = _seed(post_type=POST_TYPE_LINK, url='https://example.com/a',
              local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url=None, file_path=None,
                  thumbnail_path='app/static/posts/x_thumb.png')

    _send(s.post)

    assert _image_of(route) == {
        'type': 'Image',
        'url': 'https://test.piefed.local/static/posts/x_thumb.png'}


def test_the_image_url_stays_empty_when_the_file_has_no_paths(db_session, http_mock):
    """Unlike a post without an image, this one still has an `image`."""
    s = _seed(post_type=POST_TYPE_LINK, url='https://example.com/a',
              local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url=None, file_path=None, thumbnail_path=None)

    _send(s.post)

    assert _image_of(route) == {'type': 'Image', 'url': ''}


def test_an_image_post_with_no_image_row_does_not_crash(db_session):
    """An edit can leave an image post without an image. The community is local and nothing is sent: the test is that
    building the post does not fail.
    """
    s = _seed(post_type=POST_TYPE_IMAGE)
    assert s.post.image_id is None

    _send(s.post)


def _attachment_of(route):
    """The `attachment` of the post that was sent."""
    return _sent_activity(route)['object']['attachment']


def test_an_image_post_with_an_image_row_still_gets_its_attachment(db_session, http_mock):
    """Without this, never attaching an image would pass."""
    s = _seed(post_type=POST_TYPE_IMAGE, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url='https://example.com/pic.png',
                  alt_text='a picture')

    _send(s.post)

    assert _attachment_of(route) == [{'type': 'Image',
                                      'url': 'https://example.com/pic.png',
                                      'name': 'a picture'}]


def test_a_link_post_with_no_url_gets_no_link_attachment(db_session, http_mock):
    """Another server can send a post with a null address."""
    s = _seed(post_type=POST_TYPE_LINK, url=None, local_community=False,
              with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s.post)

    assert _attachment_of(route) == []


def test_an_event_post_with_a_url_gets_its_link_attachment(db_session, http_mock):
    """The post that is sent must match the one that is fetched, which has this link too."""
    s = _seed(post_type=POST_TYPE_EVENT, url='https://events.example/1', local_community=False,
              with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s.post)

    assert _attachment_of(route) == [{'href': 'https://events.example/1', 'type': 'Link'}]


def test_a_non_image_post_with_an_image_row_gets_no_image_attachment(db_session, http_mock):
    """An article with an image, because a link post never gets as far as the check for an image post."""
    s = _seed(post_type=POST_TYPE_ARTICLE, local_community=False,
              with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url='https://example.com/pic.png',
                  alt_text='a picture')

    _send(s.post)

    assert _attachment_of(route) == []
    assert _image_of(route) == {'type': 'Image',
                                'url': 'https://example.com/pic.png'}


def _page_of(route):
    """The post as it was sent to the community, before it was rewritten as a Note."""
    return _sent_activity(route)['object']


def test_a_poll_with_no_end_time_does_not_crash(db_session, http_mock):
    """The column may be NULL. The key must be left out, because a null would be sent as `"endTime": null`."""
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Poll(post_id=s.post.id, end_poll=None, mode='single'))
    db.session.commit()

    _send(s.post)

    page = _page_of(route)
    assert 'endTime' not in page
    assert page['type'] == 'Question'


def test_an_event_with_no_start_does_not_crash(db_session, http_mock):
    """The column may be NULL, and the start is read twice: here and for the Note."""
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=None, end=None,
                         timezone='UTC'))
    db.session.commit()

    _send(s.post)

    page = _page_of(route)
    assert 'startTime' not in page
    assert 'endTime' not in page
    assert page['type'] == 'Event'


def test_an_event_with_a_start_but_no_end_does_not_crash(db_session, http_mock):
    """The start is there and must still be sent."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 9, 0),
                         end=None, timezone='UTC'))
    db.session.commit()

    _send(s.post)

    page = _page_of(route)
    assert page['startTime'] == '2030-06-01T09:00:00+00:00'
    assert 'endTime' not in page


def test_a_poll_with_an_end_time_still_emits_endTime(db_session, http_mock):
    """Without this, never sending the times would pass."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Poll(post_id=s.post.id, end_poll=datetime(2030, 6, 1, 12, 0),
                        mode='single'))
    db.session.commit()

    _send(s.post)

    assert _page_of(route)['endTime'] == '2030-06-01T12:00:00+00:00'


def test_an_event_with_both_times_still_emits_both_keys(db_session, http_mock):
    """Without this, never sending the times would pass."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 9, 0),
                         end=datetime(2030, 6, 1, 10, 0), timezone='UTC'))
    db.session.commit()

    _send(s.post)

    page = _page_of(route)
    assert page['startTime'] == '2030-06-01T09:00:00+00:00'
    assert page['endTime'] == '2030-06-01T10:00:00+00:00'


def test_an_events_more_info_url_is_pushed_as_an_extra_link_attachment(db_session, http_mock):
    """The name lets the receiver tell it from the post's own link."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, url='https://events.example/1', local_community=False,
              with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 9, 0), timezone='UTC',
                         more_info_url='https://info.example/event'))
    db.session.commit()

    _send(s.post)

    assert _attachment_of(route) == [
        {'href': 'https://events.example/1', 'type': 'Link'},
        {'href': 'https://info.example/event', 'type': 'Link', 'name': 'More info'}]


def test_an_event_omits_the_optional_properties_it_does_not_have(db_session, http_mock):
    """A missing key is clear to other servers, a null is not."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 9, 0),
                         timezone='UTC', online_link='https://meet.example/1'))
    db.session.commit()

    _send(s.post)

    page = _page_of(route)
    event_keys = ('timezone', 'maximumAttendeeCapacity', 'participantCount', 'onlineLink', 'joinMode',
                  'externalParticipationUrl', 'anonymousParticipation', 'isOnline', 'buyTicketsLink',
                  'feeCurrency', 'feeAmount', 'location')
    assert [key for key in event_keys if key in page and page[key] is None] == []
    assert 'buyTicketsLink' not in page
    assert page['onlineLink'] == 'https://meet.example/1'
    assert page['timezone'] == 'UTC'


def test_a_poll_typed_post_with_no_poll_row_still_sends(db_session, http_mock):
    """Nothing in the database makes sure that a poll post has a Poll row."""
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _send(s.post)

    page = _page_of(route)
    assert page['type'] == 'Question'
    assert 'oneOf' not in page and 'anyOf' not in page


def test_an_event_typed_post_with_no_event_row_still_sends(db_session, http_mock):
    """Nothing in the database makes sure that an event post has an Event row. The follower's copy is checked too,
    because it reads the event a second time.
    """
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    assert 'startTime' not in _page_of(route)
    assert _sent_activity(follower_route)['object']['content'] == '<p>a post</p>'


def test_a_link_post_with_no_url_gets_its_title_as_a_paragraph(db_session, http_mock):
    """The address may be NULL, and then there is nothing to link to."""
    s = _seed(post_type=POST_TYPE_LINK, url=None, local_community=False,
              with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    assert _sent_activity(follower_route)['object']['content'] == '<p>a post</p>'


def _poll_with_choices(post, mode='single', end_poll=None):
    """A Poll for `post` with two choices. They have votes, so that a count of zero means something."""
    db.session.add(Poll(post_id=post.id, end_poll=end_poll, mode=mode))
    db.session.add(PollChoice(post_id=post.id, choice_text='yes',
                              sort_order=1, num_votes=3))
    db.session.add(PollChoice(post_id=post.id, choice_text='no',
                              sort_order=2, num_votes=4))
    db.session.commit()


def test_a_created_polls_vote_counts_are_reported_as_zero(db_session, http_mock):
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _poll_with_choices(s.post)

    _send(s.post, edit=False)

    page = _page_of(route)
    assert page['votersCount'] == 0
    assert [c['name'] for c in page['oneOf']] == ['yes', 'no']
    assert [c['replies']['totalItems'] for c in page['oneOf']] == [0, 0]


def test_an_edited_polls_vote_counts_are_reported_in_full(db_session, http_mock):
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _poll_with_choices(s.post)

    _send(s.post, edit=True)

    page = _page_of(route)
    assert page['votersCount'] == 7
    assert [c['replies']['totalItems'] for c in page['oneOf']] == [3, 4]


def test_a_multiple_choice_poll_is_delivered_under_anyOf(db_session, http_mock):
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _poll_with_choices(s.post, mode='multiple')

    _send(s.post, edit=False)

    page = _page_of(route)
    assert 'oneOf' not in page
    assert [c['name'] for c in page['anyOf']] == ['yes', 'no']


FOLLOWER_INBOX = 'https://follower.example/u/fan/inbox'


def _inward_follower(s, http_mock=None, domain='follower.example',
                     inbox=FOLLOWER_INBOX, software='mastodon',
                     with_inbox=True, instance=None):
    """Give the author a remote follower and return the route of their inbox, or None if there is none to register.

    The follower's copy is the only one sent after the post was rewritten as a Note. `instance` puts the follower on an
    existing instance. Leave out `http_mock` when nothing should arrive, because it fails a test whose route is never
    called.
    """
    if instance is None:
        instance = make_instance(domain, software=software)
    instance.inbox = inbox if with_inbox else None
    fan = make_user(instance, 'fan')
    db.session.add(UserFollower(local_user_id=s.user.id, remote_user_id=fan.id,
                                is_inward=True))
    db.session.commit()
    if http_mock is None or not with_inbox:
        return None
    return http_mock.post(instance.inbox).respond(200, json={})


def test_an_event_note_carries_its_start_localised_to_the_event_timezone(db_session, http_mock):
    """The timezone is not UTC, so that the conversion shows."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 13, 0),
                         end=None, timezone='America/New_York'))
    db.session.commit()

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['type'] == 'Note'
    assert note['content'] == ('<p>a post</p>'
                               '<p>2030-06-01T09:00:00 (America/New_York)</p>')


def test_an_event_with_no_timezone_is_localised_to_utc(db_session, http_mock):
    """Another server can send an event without a timezone."""
    from datetime import datetime
    s = _seed(post_type=POST_TYPE_EVENT, local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    db.session.add(Event(post_id=s.post.id, start=datetime(2030, 6, 1, 13, 0),
                         end=None, timezone=None))
    db.session.commit()

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['content'] == '<p>a post</p><p>2030-06-01T13:00:00 (UTC)</p>'


def _key_id_of(route, index=-1):
    """The `keyId` the request was signed with. It is the only sign of who signed, because nothing here verifies the
    signature.
    """
    return route.calls[index].request.headers['signature'].split('"')[1]


def test_a_remote_mention_resolves_and_reaches_the_delivered_activity(db_session, http_mock):
    """The activity shows that the user was found: a remote user gets no notification either way."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    remote = make_user(s.community.instance, 'remoteuser', local=False)
    assert remote.is_local() is False
    s.post.body = 'hello @remoteuser@peer.example'
    db.session.commit()

    _send(s.post)

    activity = _sent_activity(route)
    assert activity['cc'] == [remote.public_url()]
    assert {'href': remote.public_url(), 'name': remote.mention_tag(),
            'type': 'Mention'} in activity['object']['tag']
    assert Notification.query.filter_by(user_id=remote.id).count() == 0


def test_a_mentioned_recipient_lands_in_both_tag_and_cc(db_session, http_mock):
    s = _seed(body='hello @mentioned@test.piefed.local', local_community=False,
              with_keys=True)
    mentioned = make_user(s.instance, 'mentioned', local=True)
    route = _remote_inbox(s, http_mock)

    _send(s.post)

    activity = _sent_activity(route)
    expected_tag = {'href': mentioned.public_url(),
                    'name': mentioned.mention_tag(), 'type': 'Mention'}
    assert activity['object']['tag'] == [expected_tag]
    assert activity['object']['cc'] == [mentioned.public_url()]
    assert activity['cc'] == [mentioned.public_url()]


@pytest.mark.parametrize('post_type,expected', [
    (POST_TYPE_POLL, 'Question'),
    (POST_TYPE_EVENT, 'Event'),
    (POST_TYPE_ARTICLE, 'Page'),
])
def test_the_delivered_object_type_follows_the_post_type(db_session, http_mock,
                                                         post_type, expected):
    s = _seed(post_type=post_type, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    if post_type == POST_TYPE_POLL:
        db.session.add(Poll(post_id=s.post.id, end_poll=None, mode='single'))
    elif post_type == POST_TYPE_EVENT:
        db.session.add(Event(post_id=s.post.id, start=None, end=None,
                             timezone='UTC'))
    db.session.commit()

    _send(s.post)

    assert _sent_activity(route)['object']['type'] == expected


def _community_follower(s, http_mock=None, domain='fan.example',
                        software='lemmy', member_name='fan', with_inbox=True,
                        dormant=False):
    """A remote instance that follows the community through one member, and the route its deliveries arrive at.

    The community borrows the author's keys, which saves generating a second pair. `route` is None without `http_mock`
    or an inbox.
    """
    assert s.user.private_key is not None, '_seed(with_keys=True) is required'
    s.community.private_key = s.user.private_key
    s.community.public_key = s.user.public_key
    instance = make_instance(domain, software=software)
    instance.inbox = f'https://{domain}/inbox' if with_inbox else None
    instance.dormant = dormant
    member = make_user(instance, member_name, local=False)
    make_community_member(member, s.community)
    db.session.commit()
    route = (http_mock.post(instance.inbox).respond(200, json={})
             if http_mock is not None and with_inbox else None)
    return SimpleNamespace(instance=instance, member=member, route=route)


def test_a_microblog_instance_gets_the_announce_on_create(db_session, http_mock):
    """Microblog software gets the post's id, not the whole Create."""
    s = _seed(with_keys=True)
    assert s.community.is_local() is True
    fan = _community_follower(s, http_mock, software='mastodon')

    _send(s.post, edit=False)

    announce = _sent_activity(fan.route)
    assert announce['type'] == 'Announce'
    assert announce['object'] == s.post.ap_id
    assert announce['actor'] == s.community.public_url()
    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_a_microblog_instance_gets_the_create_directly_on_edit(db_session, http_mock):
    """An edit goes out as the author's own Update, signed by the author."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock, software='mastodon')

    _send(s.post, edit=True)

    activity = _sent_activity(fan.route)
    assert activity['type'] == 'Update'
    assert activity['object']['id'] == s.post.public_url()
    assert _key_id_of(fan.route) == s.user.public_url() + '#main-key'


def test_a_lemmy_instance_gets_the_group_announce(db_session, http_mock):
    """The Announce has a `cc` of its own, which must not end up in the Create inside it."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock, software='lemmy')

    _send(s.post, edit=False)

    announce = _sent_activity(fan.route)
    assert announce['type'] == 'Announce'
    assert announce['object']['type'] == 'Create'
    assert announce['object']['object']['id'] == s.post.public_url()
    assert announce['cc'] == [s.community.ap_followers_url]
    assert announce['object']['cc'] == []
    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_a_poll_does_not_mark_the_domain_as_sent_to(db_session, http_mock):
    """Mastodon does not understand the Announce of a poll, so its instance must stay open for the copy to a mentioned
    user. The community member is mentioned here, and gets both.
    """
    s = _seed(post_type=POST_TYPE_POLL, body='hello @fan@fan.example',
              with_keys=True)
    fan = _community_follower(s, http_mock, software='lemmy')
    db.session.add(Poll(post_id=s.post.id, end_poll=None, mode='single'))
    db.session.commit()

    _send(s.post)

    assert len(fan.route.calls) == 2
    assert _sent_activity(fan.route, index=0)['type'] == 'Announce'
    second = _sent_activity(fan.route, index=1)
    assert second['type'] == 'Create'
    assert second['object']['type'] == 'Question'


def test_a_non_poll_marks_the_domain_as_sent_to(db_session, http_mock):
    """The same as above with an article: the mentioned member already has the Announce and gets no copy."""
    s = _seed(post_type=POST_TYPE_ARTICLE, body='hello @fan@fan.example',
              with_keys=True)
    fan = _community_follower(s, http_mock, software='lemmy')

    _send(s.post)

    assert len(fan.route.calls) == 1
    assert _sent_activity(fan.route)['type'] == 'Announce'


def test_a_remote_community_receives_the_create_at_its_inbox(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    assert s.community.is_local() is False
    route = _remote_inbox(s, http_mock)

    _send(s.post)

    assert len(route.calls) == 1
    assert str(route.calls[0].request.url) == PEER_INBOX
    activity = _sent_activity(route)
    assert activity['type'] == 'Create'
    assert activity['object']['type'] == 'Page'
    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_the_remote_communitys_domain_is_marked_as_sent_to(db_session, http_mock):
    """The instance's inbox is the community's inbox here, so a second delivery would show up on the same route."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    s.community.instance.inbox = PEER_INBOX
    make_user(s.community.instance, 'remoteuser', local=False)
    s.post.body = 'hello @remoteuser@peer.example'
    db.session.commit()

    _send(s.post)

    assert len(route.calls) == 1
    assert _sent_activity(route)['type'] == 'Create'


def test_a_dormant_follower_instance_is_skipped(db_session):
    """The two queries show that the rows are right and that only being dormant keeps the instance out. It is the query
    that leaves it out, not the check in `send_post`.
    """
    s = _seed(with_keys=True)
    fan = _community_follower(s, dormant=True)

    assert s.community.following_instances() == []
    assert s.community.following_instances(include_dormant=True) == [fan.instance]

    _send(s.post)

    assert ActivityPubLog.query.count() == 0


def test_an_inboxless_follower_instance_is_skipped(db_session):
    """The query does return the instance, so the check for an inbox is what skips it. The log shows that nothing was
    tried: a send to a missing inbox makes no request, but it does write a row.
    """
    s = _seed(with_keys=True)
    fan = _community_follower(s, with_inbox=False)

    assert s.community.following_instances() == [fan.instance]
    assert fan.instance.inbox is None

    _send(s.post)

    assert ActivityPubLog.query.count() == 0


def test_a_local_communitys_amended_copy_carries_the_context_key_last(db_session, http_mock):
    """`@context` is last because it was removed for the Announce and added again. That does not show who added it:
    `post_request` would put it in the same place.
    """
    s = _seed(with_keys=True)
    assert s.community.is_local() is True
    route = _inward_follower(s, http_mock)

    _send(s.post)

    activity = _sent_activity(route)
    assert activity['@context'] == default_context()
    assert list(activity)[-1] == '@context'


def test_a_remote_communitys_amended_copy_keeps_the_context_it_started_with(db_session, http_mock):
    """`@context` is not last here, which shows that it was never removed."""
    s = _seed(local_community=False, with_keys=True)
    assert s.community.is_local() is False
    community_route = _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    for route in (community_route, follower_route):
        activity = _sent_activity(route)
        assert activity['@context'] == default_context()
        assert list(activity)[6] == '@context'
        assert list(activity)[-1] == 'audience'


def test_the_amended_note_drops_the_name_the_page_carried(db_session, http_mock):
    """The community's copy, sent before the change, shows what it was."""
    s = _seed(local_community=False, with_keys=True)
    community_route = _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    assert _page_of(community_route)['name'] == 'a post'
    assert 'name' not in _sent_activity(follower_route)['object']


def test_a_page_is_retyped_as_a_note(db_session, http_mock):
    """The community's copy, sent before the change, shows what it was."""
    s = _seed(local_community=False, with_keys=True)
    community_route = _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    assert _page_of(community_route)['type'] == 'Page'
    assert _sent_activity(follower_route)['object']['type'] == 'Note'


def test_a_poll_note_keeps_its_question_type_and_stays_empty(db_session, http_mock):
    """Other posts get their title or a link here."""
    s = _seed(post_type=POST_TYPE_POLL, local_community=False, with_keys=True)
    community_route = _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    db.session.add(Poll(post_id=s.post.id, end_poll=None, mode='single'))
    db.session.commit()

    _send(s.post)

    assert _page_of(community_route)['content'] == '<p>a post</p>'
    note = _sent_activity(follower_route)['object']
    assert note['type'] == 'Question'
    assert note['content'] == ''


@pytest.mark.parametrize('post_type', [POST_TYPE_LINK, POST_TYPE_VIDEO])
def test_a_link_or_video_note_gets_an_anchor_to_its_url(db_session, http_mock,
                                                        post_type):
    s = _seed(post_type=post_type, url='https://example.com/x',
              local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['content'] == '<p><a href=https://example.com/x>a post</a></p>'


def test_an_article_note_gets_its_title_as_a_paragraph(db_session, http_mock):
    """Without a language there is no `contentMap`. `inReplyTo` must be there and null."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['content'] == '<p>a post</p>'
    assert 'contentMap' not in note
    assert note['inReplyTo'] is None


def test_a_post_body_is_appended_to_the_amended_note(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    s.post.body_html = '<p>the body</p>'
    db.session.commit()

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['content'] == '<p>a post</p><p>the body</p>'


def test_a_note_with_a_language_carries_a_content_map(db_session, http_mock):
    """Not English, which is the default for a post without a language."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    language = Language(code='fr', name='French')
    db.session.add(language)
    db.session.commit()
    s.post.language_id = language.id
    db.session.commit()

    _send(s.post)

    note = _sent_activity(follower_route)['object']
    assert note['contentMap'] == {'fr': '<p>a post</p>'}


def test_each_follower_is_appended_to_the_activitys_cc(db_session, http_mock):
    """The mentioned user shows that the followers are added to `cc` and do not replace it."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    follower_route = _inward_follower(s, http_mock)
    mentioned = make_user(s.community.instance, 'remoteuser', local=False)
    s.post.body = 'hello @remoteuser@peer.example'
    db.session.commit()

    _send(s.post)

    assert _sent_activity(follower_route)['cc'] == [
        mentioned.public_url(), 'https://follower.example/users/fan']


def test_a_follower_row_with_no_user_is_skipped(db_session, http_mock):
    """`remote_user_id` may be NULL. A real follower is needed as well, or nothing would be sent."""
    s = _seed(with_keys=True)
    route = _inward_follower(s, http_mock)
    db.session.add(UserFollower(local_user_id=s.user.id, remote_user_id=None,
                                is_inward=True))
    db.session.commit()

    _send(s.post)

    assert _sent_activity(route)['cc'] == ['https://follower.example/users/fan']


def test_a_follower_on_an_already_delivered_domain_is_skipped(db_session, http_mock):
    """The follower's instance has the community's inbox here, so a second delivery would show up on the same route."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _inward_follower(s, instance=s.community.instance, inbox=PEER_INBOX)

    _send(s.post)

    assert len(route.calls) == 1
    assert ActivityPubLog.query.count() == 1


def test_a_piefed_follower_instance_is_skipped(db_session, http_mock):
    """PieFed instances are served by the communities. The community is remote, because a local one would send this
    instance an Announce.
    """
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    _inward_follower(s, domain='piefed.example', software='piefed',
                     inbox='https://piefed.example/inbox')

    _send(s.post)

    assert ActivityPubLog.query.count() == 1


def test_a_follower_instance_with_no_inbox_gets_no_amended_copy(db_session, http_mock):
    """The one row is the delivery to the community. A send to a missing inbox makes no request, but it would write a
    second row.
    """
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    _inward_follower(s, with_inbox=False)

    _send(s.post)

    assert Instance.query.filter_by(domain='follower.example').one().inbox is None
    assert ActivityPubLog.query.count() == 1


def test_a_follower_instance_the_author_has_blocked_is_skipped(db_session, http_mock):
    """The query does return the instance, so only the block can keep it out. The one row is the delivery to the
    community.
    """
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    _inward_follower(s)
    follower_instance = Instance.query.filter_by(domain='follower.example').one()
    make_instance_block(s.user, follower_instance)

    assert s.user.following_instances() == [follower_instance]

    _send(s.post)

    assert ActivityPubLog.query.count() == 1


def test_a_defederated_follower_instance_is_skipped(db_session, http_mock):
    """Only the follower's instance is banned, so the community still gets its delivery."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _inward_follower(s)
    db.session.add(BannedInstances(domain='follower.example'))
    db.session.commit()

    _send(s.post)

    assert len(route.calls) == 1
    assert ActivityPubLog.query.count() == 1


def _make_deliverable(s, inbox=PEER_INBOX):
    """Give the community a remote instance and an inbox, without a route for it. `http_mock` fails a test whose route
    is never called, so the tests that expect no delivery use this alone.
    """
    s.community.instance_id = _peer().id
    s.community.ap_inbox_url = inbox
    db.session.commit()


def _recording_task_session(monkeypatch):
    """Make `get_task_session` return a real Session that records `rollback` and `close`, in order, in the returned
    object's `calls`.

    The patch is on the pages module, which imports the name: a patch of `app.utils` would record nothing.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.pages as pages_module

    record = SimpleNamespace(calls=[])

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            record.calls.append('rollback')
            return real_rollback()

        def close():
            record.calls.append('close')
            return real_close()

        session.rollback = rollback
        session.close = close
        return session

    monkeypatch.setattr(pages_module, 'get_task_session', _make)
    return record


def _move(s, target=None):
    """Move the post from its community to `target`, by default a new one."""
    if target is None:
        target = make_community('c2')
        db.session.commit()
    return move_object(db.session, s.user.id, s.post, origin=s.community,
                       target=target)


def test_a_remote_community_receives_the_bare_move(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _move(s)

    assert route.called
    assert _sent_activity(route)['type'] == 'Move'


def test_a_local_only_community_does_not_federate_the_move(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.local_only = True
    db.session.commit()

    _move(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_dormant_instance_does_not_receive_the_move(db_session, http_mock):
    """It is the community's own instance that is offline here, not a follower's."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.instance.dormant = True
    db.session.commit()

    _move(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_private_community_does_not_federate_the_move(db_session, http_mock):
    """`local_only` stays False, or the test would pass without the check for `private`."""
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    s.community.private = True
    db.session.commit()

    _move(s)

    assert db.session.query(ActivityPubLog).count() == 0


from app.utils import TaskError


def test_a_non_community_origin_raises_task_error(db_session):
    """Origin and target are checked separately, so each has its own test."""
    s = _seed(with_keys=True)
    target = make_community('c2')
    db.session.commit()

    with pytest.raises(TaskError):
        move_object(db.session, s.user.id, s.post, origin=s.post, target=target)


def test_a_non_community_target_raises_task_error(db_session):
    s = _seed(with_keys=True)

    with pytest.raises(TaskError):
        move_object(db.session, s.user.id, s.post, origin=s.community,
                    target=s.post)


def test_the_remote_move_carries_its_full_key_set_and_keeps_its_context(
        db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    target = make_community('c2')
    db.session.commit()

    _move(s, target=target)

    sent = _sent_activity(route)
    assert sent['type'] == 'Move'
    assert set(sent) == {'id', 'type', 'actor', 'object', '@context',
                         'origin', 'target', 'to', 'cc'}
    assert sent['actor'] == s.user.public_url()
    assert sent['object'] == s.post.public_url()
    assert sent['origin'] == s.community.public_url()
    assert sent['target'] == target.public_url()
    assert sent['origin'] != sent['target']
    assert sent['to'] == ['https://www.w3.org/ns/activitystreams#Public']
    assert sent['cc'] == [s.community.public_url()]


def test_the_remote_move_is_signed_as_the_user(db_session, http_mock):
    """An Announce is signed by the community instead."""
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    _move(s)

    assert _key_id_of(route) == s.user.public_url() + '#main-key'


def test_a_local_community_announces_the_move_and_strips_its_inner_context(
        db_session, http_mock):
    """Only the outermost object may carry an `@context`, and the two `cc` lists must stay apart."""
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    _move(s)

    sent = _sent_activity(fan.route)
    assert sent['type'] == 'Announce'
    assert '@context' in sent
    assert sent['actor'] == s.community.public_url()
    assert sent['object']['type'] == 'Move'
    assert '@context' not in sent['object']
    assert sent['cc'] == [s.community.ap_followers_url]
    assert sent['object']['cc'] == [s.community.public_url()]


def test_the_announced_move_is_signed_as_the_community(db_session, http_mock):
    s = _seed(with_keys=True)
    fan = _community_follower(s, http_mock)

    _move(s)

    assert _key_id_of(fan.route) == s.community.public_url() + '#main-key'


def test_a_local_community_with_no_followers_sends_no_move(db_session, http_mock):
    s = _seed(with_keys=True)

    _move(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_a_following_instance_without_an_inbox_gets_no_move(db_session, http_mock):
    """The log shows that nothing was tried: a send to a missing inbox makes no request, but it does write a row."""
    s = _seed(with_keys=True)
    _community_follower(s, http_mock, with_inbox=False)

    _move(s)

    assert db.session.query(ActivityPubLog).count() == 0


def test_one_following_instance_is_skipped_while_another_receives_the_move(
        db_session, http_mock, monkeypatch):
    """The skipped instance comes first, so a loop that stopped at it would deliver nothing. The query behind
    `following_instances` has no order, so the test sets one.
    """
    s = _seed(with_keys=True)
    mute = _community_follower(s, http_mock, domain='mute.example',
                        member_name='mute', with_inbox=False)
    good = _community_follower(s, http_mock, domain='fan.example',
                               member_name='fan')
    monkeypatch.setattr(s.community, 'following_instances',
                        lambda *a, **kw: [mute.instance, good.instance])

    _move(s)

    assert good.route.call_count == 1
    assert db.session.query(ActivityPubLog).count() == 1


def test_move_post_delivers_a_move(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    target = make_community('c2')
    db.session.commit()

    move_post(None, s.user.id, s.community.id, target.id, s.post.id)

    assert _sent_activity(route)['type'] == 'Move'


def test_move_post_does_nothing_when_the_post_is_missing(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    target = make_community('c2')
    db.session.commit()

    move_post(None, s.user.id, s.community.id, target.id, s.post.id + 1000)

    assert db.session.query(ActivityPubLog).count() == 0


def test_move_post_does_nothing_when_the_post_is_deleted(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    _make_deliverable(s)
    target = make_community('c2')
    s.post.deleted = True
    db.session.commit()

    move_post(None, s.user.id, s.community.id, target.id, s.post.id)

    assert db.session.query(ActivityPubLog).count() == 0


def test_move_post_rolls_back_and_re_raises_on_a_bad_community(
        db_session, monkeypatch):
    """The exception alone would look the same without the rollback, so the calls are recorded. Unlike a missing post, a
    missing community is an error.
    """
    s = _seed(with_keys=True)
    record = _recording_task_session(monkeypatch)

    with pytest.raises(TaskError):
        move_post(None, s.user.id, s.community.id, s.community.id + 1000,
                  s.post.id)

    assert record.calls == ['rollback', 'close']


def test_move_post_closes_the_session_on_the_happy_path(
        db_session, http_mock, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    s = _seed(local_community=False, with_keys=True)
    _remote_inbox(s, http_mock)
    target = make_community('c2')
    db.session.commit()
    record = _recording_task_session(monkeypatch)

    move_post(None, s.user.id, s.community.id, target.id, s.post.id)

    assert record.calls == ['close']


def test_make_post_delivers_a_create(db_session, http_mock):
    s = _seed(local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)

    make_post_task(None, s.post.id)

    assert _sent_activity(route)['type'] == 'Create'


def test_make_post_rolls_back_and_closes_when_send_post_raises(
        db_session, monkeypatch):
    """The exception alone would look the same without the rollback, so the calls are recorded."""
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        make_post_task(None, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_edit_post_rolls_back_and_closes_when_send_post_raises(
        db_session, monkeypatch):
    """The exception alone would look the same without the rollback, so the calls are recorded."""
    s = _seed()
    record = _recording_task_session(monkeypatch)

    with pytest.raises(AttributeError):
        edit_post(None, s.post.id + 1000)

    assert record.calls == ['rollback', 'close']


def test_a_gallery_post_pushes_every_picture_in_order_then_a_link_to_the_post(db_session, http_mock):
    """PieFed rebuilds the gallery from the Documents, other software shows only `image`. The picture with
    `GALLERY_BLOCKED_WEIGHT` is a marker for blocked rows and must not go out.
    """
    from app.models import File, GALLERY_BLOCKED_WEIGHT, post_file
    s = _seed(post_type=POST_TYPE_GALLERY, local_community=False, with_keys=True)
    route = _remote_inbox(s, http_mock)
    _attach_image(s.post, source_url='https://example.com/composite.png', alt_text='thumbnail')
    files = [File(source_url=f'https://example.com/{n}.png', alt_text=alt) for n, alt in ((1, 'one'), (0, 'zero'), (9, None))]
    db.session.add_all(files)
    db.session.flush()
    for file, weight in zip(files, (1, 0, GALLERY_BLOCKED_WEIGHT)):
        db.session.execute(post_file.insert().values(post_id=s.post.id, file_id=file.id, weight=weight))
    s.post.gallery_count = 2
    db.session.commit()

    _send(s.post)

    assert [(item['type'], item.get('url') or item.get('href'), item.get('name'))
            for item in _attachment_of(route)] == [('Document', 'https://example.com/0.png', 'zero'),
                                                   ('Document', 'https://example.com/1.png', 'one'),
                                                   ('Link', s.post.public_url(), None)]


@pytest.fixture
def sent_inboxes(monkeypatch):
    """Every inbox a delivery went to, in order, recorded in place of signing and sending."""
    inboxes = []
    monkeypatch.setattr('app.shared.tasks.pages.send_post_request',
                        lambda inbox, *args, **kwargs: inboxes.append(inbox))
    return inboxes


@pytest.mark.parametrize('feed, followers_sent', [('microblog', False), ('community', True), ('all', True)])
def test_a_community_post_reaches_the_authors_followers_as_their_feed_says(db_session, sent_inboxes, feed,
                                                                          followers_sent):
    s = _seed(local_community=False)
    s.user.microblog_feed = feed
    s.community.instance_id = _peer().id
    s.community.ap_inbox_url = PEER_INBOX
    _inward_follower(s)

    _send(s.post)

    assert sent_inboxes == [PEER_INBOX] + ([FOLLOWER_INBOX] if followers_sent else [])


def test_a_followers_only_post_reaches_the_followers_whatever_the_feed(db_session, sent_inboxes):
    """The author addressed it to their followers, so their feed setting does not limit it."""
    s = _seed()
    s.user.microblog_feed = 'microblog'
    s.post.visibility = VISIBILITY_FOLLOWERS
    _inward_follower(s)
    UserFollower.query.filter_by(local_user_id=s.user.id).one().is_accepted = True   # only accepted ones are let in
    db.session.commit()

    _send(s.post)

    assert sent_inboxes == [FOLLOWER_INBOX]


def test_an_event_in_the_microblogs_community_reaches_the_followers_by_default(db_session, sent_inboxes):
    """An event is not sent as a Note like other microblog posts, but it still counts as one, and every feed carries
    those.
    """
    s = _seed(post_type=POST_TYPE_EVENT)
    s.community.kind = COMMUNITY_KIND_MICROBLOGS
    assert s.user.microblog_feed == 'community'
    s.user.microblog_feed = 'microblog'
    _inward_follower(s)

    _send(s.post)

    assert sent_inboxes == [FOLLOWER_INBOX]


@pytest.mark.parametrize('unreachable', ['blocked', 'banned', 'no inbox', 'dormant'])
def test_a_publicly_mentioned_person_is_not_sent_a_post_their_host_may_not_have(db_session, sent_inboxes, unreachable):
    """The same rule as for the author's followers; a second mention, on a host in good order, still gets its copy."""
    s = _seed(body='hello @someone@peer.example and @other@fine.example', with_keys=True)
    peer, fine = _peer(), _peer('fine.example')
    peer.inbox, fine.inbox = 'https://peer.example/inbox', 'https://fine.example/inbox'
    make_user(peer, 'someone')
    make_user(fine, 'other')
    if unreachable == 'blocked':
        make_instance_block(s.user, peer)
    elif unreachable == 'no inbox':
        peer.inbox = None
    elif unreachable == 'dormant':
        peer.dormant = True
    elif unreachable == 'banned':
        db.session.add(BannedInstances(domain='peer.example', reason='test'))
    db.session.commit()

    _send(s.post)

    assert sent_inboxes == ['https://fine.example/inbox']
