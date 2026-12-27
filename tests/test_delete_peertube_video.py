"""delete_object for a video in a local video_channel community: PeerTube takes the Delete only from the channel's owner
account, and a restore as the author's Create again.
"""
import pytest

from app import db
from app.activitypub.serializers import peertube_video
from app.constants import POST_TYPE_ARTICLE
from app.shared.tasks.deletes import delete_object
from tests.factories import make_follow, make_instance, make_user
from tests.peertube_video_fixtures import _example_hosts_resolve_without_a_resolver


@pytest.fixture
def owner(peertube_video_video_post):
    user = make_user(peertube_video_video_post.author.instance, 'owner', local=True, with_keys=True)
    peertube_video_video_post.community.user_id = user.id
    db.session.commit()
    return user


@pytest.fixture
def moderator(peertube_video_video_post):
    return make_user(peertube_video_video_post.author.instance, 'mod', local=True, with_keys=True)


def test_peertube_gets_the_owners_delete(peertube_video_sent, peertube_video_video_post, owner):
    delete_object(peertube_video_video_post.author.id, peertube_video_video_post, is_post=True, session=db.session)
    body, key = peertube_video_sent['https://peertube.example/inbox']
    # An embedded Tombstone, because PeerTube reads `activity.object.id`.
    assert (body['type'], body['actor'], body['object']) == \
        ('Delete', owner.public_url(), {'id': peertube_video_video_post.public_url(), 'type': 'Tombstone'})
    assert key == owner.public_url() + '#main-key'
    plain = peertube_video_sent['https://follower.example/inbox'][0]  # unchanged by the owner's copy
    assert (plain['type'], plain['actor']) == ('Delete', peertube_video_video_post.author.public_url())


def test_a_moderators_removal_is_still_signed_by_the_owner(peertube_video_sent, peertube_video_video_post, owner, moderator):
    delete_object(moderator.id, peertube_video_video_post, is_post=True, reason='spam', session=db.session)
    assert peertube_video_sent['https://peertube.example/inbox'][0]['actor'] == owner.public_url()


def test_other_followers_keep_the_communitys_announce(peertube_video_sent, peertube_video_video_post, owner):
    """Lemmy keeps the community's Announce. Mastodon deletes a status only at its author's word, so it gets the
    author's own Delete.
    """
    delete_object(peertube_video_video_post.author.id, peertube_video_video_post, is_post=True, session=db.session)
    assert peertube_video_sent['https://lemmy.example/inbox'][0]['type'] == 'Announce'
    delete = peertube_video_sent['https://mastodon.example/inbox'][0]
    assert (delete['type'], delete['actor']) == ('Delete', peertube_video_video_post.author.public_url())


def _author_follows_peertube(video_post):
    peertube = next(i for i in video_post.community.following_instances() if i.software == 'peertube')
    follower = make_user(peertube, 'ptfan')
    follower.ap_profile_id = follower.ap_public_url = 'https://peertube.example/users/ptfan'
    db.session.commit()
    make_follow(video_post.author, follower, is_inward=True)


def _assert_no_owner_sends_peertube_only_the_authors_delete(sent, video_post, caplog):
    _author_follows_peertube(video_post)
    with caplog.at_level('WARNING'):
        delete_object(video_post.author.id, video_post, is_post=True, session=db.session)
    body, key = sent['https://peertube.example/inbox']
    assert (body['type'], body['actor']) == ('Delete', video_post.author.public_url())  # via the author's followers
    assert key == video_post.author.public_url() + '#main-key'
    assert sent['https://lemmy.example/inbox'][0]['type'] == 'Announce'
    assert f'community {video_post.community.id}' in caplog.text and f'video {video_post.id}' in caplog.text


def test_without_an_owner_peertube_is_not_marked_sent(peertube_video_sent, peertube_video_video_post, caplog):
    peertube_video_video_post.community.user_id = None
    db.session.commit()
    _assert_no_owner_sends_peertube_only_the_authors_delete(peertube_video_sent, peertube_video_video_post, caplog)


def test_a_remote_owner_cannot_sign(peertube_video_sent, peertube_video_video_post, caplog):
    peertube_video_video_post.community.user_id = make_user(make_instance('far.example'), 'far').id
    db.session.commit()
    _assert_no_owner_sends_peertube_only_the_authors_delete(peertube_video_sent, peertube_video_video_post, caplog)


def test_a_deleted_owner_cannot_sign(peertube_video_sent, peertube_video_video_post, owner, caplog):
    owner.deleted = True
    db.session.commit()
    _assert_no_owner_sends_peertube_only_the_authors_delete(peertube_video_sent, peertube_video_video_post, caplog)


def test_a_restore_sends_peertube_the_create_again(peertube_video_sent, peertube_video_video_post):
    delete_object(peertube_video_video_post.author.id, peertube_video_video_post, is_post=True, is_restore=True, session=db.session)
    body, key = peertube_video_sent['https://peertube.example/inbox']
    assert (body['type'], body['actor']) == ('Create', peertube_video_video_post.author.public_url())
    assert body['object'] == peertube_video(peertube_video_video_post)
    assert key == peertube_video_video_post.author.public_url() + '#main-key'


def test_a_page_post_keeps_the_announce_for_peertube(peertube_video_sent, peertube_video_video_post, owner):
    peertube_video_video_post.type = POST_TYPE_ARTICLE
    delete_object(peertube_video_video_post.author.id, peertube_video_video_post, is_post=True, session=db.session)
    assert peertube_video_sent['https://peertube.example/inbox'][0]['type'] == 'Announce'


def test_nothing_to_delete_sends_nothing(peertube_video_sent):
    """A purge can remove the object before the task runs."""
    assert delete_object(1, None) is None
    assert peertube_video_sent.calls == []
