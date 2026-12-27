"""Who a feed's deletion is announced to: `remote_subscriber_inboxes` in app/shared/feed.py. `delete_feed` calls it
while the feed's rows still exist and passes the result to the celery task that sends the activity.
"""
import pytest
from unittest.mock import patch

from app import db
from app.models import FeedMember, User
from app.shared.feed import remote_subscriber_inboxes
from tests.factories import (make_feed, make_feed_member, make_instance,
                             make_local_feed, make_user, seed_community_owner)


@pytest.fixture
def scene(app, db_session):
    """A public feed with an owner, and an instance remote members live on."""
    from types import SimpleNamespace

    instance = seed_community_owner('remote.example')
    owner = make_user(instance, 'feedowner')
    feed = make_feed(instance, 'recipientfeed')
    feed.user_id = owner.id
    feed.public = True
    db.session.commit()
    return SimpleNamespace(instance=instance, owner=owner, feed=feed)


def a_remote_member(scene, name, domain='remote.example', inbox=None, online=True,
                    dormant=False, gone=False):
    """Subscribe a new remote user on `domain` to the scene's feed, setting that instance's inbox and health."""
    instance = (scene.instance if domain == 'remote.example'
                else make_instance(domain))
    instance.inbox = inbox if inbox is not None else f'https://{domain}/inbox'
    instance.dormant = dormant
    instance.gone_forever = gone
    member = make_user(instance, name, local=False)
    db.session.commit()
    make_feed_member(member, scene.feed)
    db.session.commit()
    return member


def inboxes(scene, banned=False):
    """The function's answer, with `instance_banned` fixed so a test need not create a ban."""
    with patch('app.shared.feed.instance_banned', return_value=banned):
        return remote_subscriber_inboxes(scene.feed)


class TestWhoIsIncluded:
    """Subscribers whose instance gets the announcement."""

    def test_a_remote_member(self, scene):
        a_remote_member(scene, 'remoteone')

        assert inboxes(scene) == ['https://remote.example/inbox']

    def test_a_feed_with_no_members(self, scene):
        assert inboxes(scene) == []

    def test_two_members_on_different_instances(self, scene):
        a_remote_member(scene, 'onehere')
        a_remote_member(scene, 'onethere', domain='other.example')

        assert sorted(inboxes(scene)) == ['https://other.example/inbox',
                                          'https://remote.example/inbox']

    def test_two_members_on_the_same_instance_give_one_inbox(self, scene):
        a_remote_member(scene, 'first')
        a_remote_member(scene, 'second')

        assert inboxes(scene) == ['https://remote.example/inbox']


class TestWhoIsSkipped:
    """Subscribers left out: the owner, local members, and instances that cannot or should not be sent to."""

    def test_the_feeds_owner(self, scene):
        """The owner is the one deleting it."""
        make_feed_member(scene.owner, scene.feed)
        db.session.commit()

        assert inboxes(scene) == []

    def test_a_local_member(self, scene):
        local = make_user(scene.instance, 'localfan', local=True)
        db.session.commit()
        make_feed_member(local, scene.feed)
        db.session.commit()

        assert inboxes(scene) == []

    def test_an_instance_with_no_inbox(self, scene):
        a_remote_member(scene, 'noinbox', inbox='')

        assert inboxes(scene) == []

    def test_a_banned_instance(self, scene):
        a_remote_member(scene, 'bannedone')

        assert inboxes(scene, banned=True) == []

    def test_a_dormant_instance(self, scene):
        a_remote_member(scene, 'dormantone', dormant=True)

        assert inboxes(scene) == []

    def test_an_instance_that_is_gone_for_good(self, scene):
        a_remote_member(scene, 'goneone', gone=True)

        assert inboxes(scene) == []

    def test_a_member_whose_user_row_has_gone(self, scene, monkeypatch):
        """The foreign key on `FeedMember.user_id` stops a membership without a user from being committed, so the
        missing row is simulated at `session.get`.
        """
        member = a_remote_member(scene, 'vanishing')
        real_get = db.session.get

        def get(model, identity, *arguments, **keywords):
            if model is User and identity == member.id:
                return None
            return real_get(model, identity, *arguments, **keywords)

        monkeypatch.setattr(db.session, 'get', get)

        assert inboxes(scene) == []


class TestOnlyThisFeed:
    """The recipients are those of the feed being deleted."""

    def test_another_feeds_member_is_not_included(self, scene):
        other = make_feed(scene.instance, 'otherfeed')
        other.user_id = scene.owner.id
        db.session.commit()
        outsider = make_user(make_instance('elsewhere.example'), 'outsider',
                             local=False)
        outsider.instance.inbox = 'https://elsewhere.example/inbox'
        db.session.commit()
        make_feed_member(outsider, other)
        a_remote_member(scene, 'insider')

        assert inboxes(scene) == ['https://remote.example/inbox']
