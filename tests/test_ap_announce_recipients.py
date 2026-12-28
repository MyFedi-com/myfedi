"""`announce_activity_to_followers`: which instances a local community's Announce reaches, how it is sent, and
what the envelope holds.

A report (`Flag`) names a suspect and a reporter, so it goes only to the instances hosting the community's
moderators and to the reported author's instance (`admin_instance_id`), whose admins can act on it.
Everything else goes to every reachable, unbanned instance with a member, except the one that hosts the
activity's author.

The sends and the notification server's Redis are recorded, and `instance_banned` is a predicate the test
controls. The instances, memberships and ActivityBatch rows are real.
"""
import json

import pytest
from unittest.mock import patch

from flask import g

from app import db
from app.activitypub.routes import announce_activity_to_followers
from app.models import ActivityBatch, Instance, Site
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'


@pytest.fixture
def env(app, db_session):
    """A local community with four remote member instances: `mod_host` has a moderator, `plain_host` an ordinary
    member, `suspect_host` the reported author, and `creator_host` the account whose activity is relayed.
    """
    from types import SimpleNamespace
    site = db.session.get(Site, 1)
    site.private_instance = False
    g.site = site
    g.admin_ids = []
    db.session.commit()
    local = make_instance(HOST, software='piefed')
    # The send loop skips a host without an inbox, so the local instance needs one for a wrong send to show.
    local.inbox = f'https://{HOST}/inbox'
    make_user(local, 'founder', local=True)
    community = make_community('general')
    db.session.commit()

    hosts = {}
    for name in ('mod_host', 'plain_host', 'suspect_host', 'creator_host'):
        instance = make_instance(f'{name.replace("_", "-")}.test', software='lemmy')
        instance.inbox = f'https://{name.replace("_", "-")}.test/inbox'
        hosts[name] = instance
    db.session.commit()

    moderator = make_user(hosts['mod_host'], 'amod')
    plain = make_user(hosts['plain_host'], 'aplain')
    suspect = make_user(hosts['suspect_host'], 'asuspect')
    creator = make_user(hosts['creator_host'], 'acreator')
    db.session.commit()
    make_community_member(moderator, community, is_moderator=True)
    make_community_member(plain, community)
    make_community_member(suspect, community)
    make_community_member(creator, community)
    db.session.commit()

    return SimpleNamespace(community=community, creator=creator, suspect=suspect,
                           moderator=moderator, plain=plain, local=local, **hosts)


def _announce(env, activity=None, banned_inboxes=(), **kwargs):
    """Call the function and return (inboxes sent to, inboxes signed for the notification server, published
    Redis messages).
    """
    from app.activitypub.routes import announce_activity_to_followers

    sent, async_calls, published, woken = [], [], [], []

    def record_fast(inbox, private_key, key_id, payload):
        sent.append(inbox)

    def record_signed(inbox, payload, private_key, key_id, send_via_async=False):
        async_calls.append(inbox)
        return (inbox, {'Signature': 'x'}, json.dumps(payload).encode())

    class _Redis:
        def publish(self, channel, body):
            published.append((channel, json.loads(body)))

    document = activity if activity is not None else {
        '@context': ['https://www.w3.org/ns/activitystreams'],
        'id': 'https://creator-host.test/activities/1', 'type': 'Create',
        'actor': 'https://creator-host.test/u/acreator',
        'object': {'id': 'https://creator-host.test/p/1', 'type': 'Page'}}

    real_awaken = routes_awaken()

    def record_awaken(instance):
        woken.append(instance)
        return real_awaken(instance)

    with patch('app.activitypub.routes.send_to_remote_instance_fast',
               side_effect=record_fast), \
            patch('app.activitypub.routes.instance_banned',
                  side_effect=lambda inbox: inbox in banned_inboxes), \
            patch('app.activitypub.routes.awaken_dormant_instance',
                  side_effect=record_awaken), \
            patch('app.activitypub.signature.HttpSignature.signed_request',
                  side_effect=record_signed), \
            patch('app.redis_client', _Redis()):
        announce_activity_to_followers(env.community, env.creator, document, **kwargs)

    # The function's later guards skip a None silently, so the list itself is checked on every call.
    assert all(entry is not None for entry in woken), woken

    return sent, async_calls, published


def routes_awaken():
    from app.utils import awaken_dormant_instance
    return awaken_dormant_instance


class TestWhenNothingIsAnnounced:
    def test_a_remote_community_relays_nothing(self, env):
        """The community's own instance does that."""
        env.community.ap_id = 'general@peer.test'
        env.community.ap_profile_id = 'https://peer.test/c/general'
        db.session.commit()
        assert env.community.is_local() is False

        sent, _, _ = _announce(env)

        assert sent == []

    def test_a_banned_creator_relays_nothing(self, env):
        env.creator.banned = True
        db.session.commit()

        sent, _, _ = _announce(env)

        assert sent == []

    def test_an_unbanned_creator_on_a_local_community_relays(self, env):
        sent, _, _ = _announce(env)

        assert sorted(sent) == ['https://mod-host.test/inbox',
                                'https://plain-host.test/inbox',
                                'https://suspect-host.test/inbox']


class TestAReport:
    def test_a_report_skips_an_instance_that_only_hosts_a_subscriber(self, env):
        """`plain_host` has a member and no moderator. Without `mod_hosts_only=True`, every report would be
        broadcast to every subscribing instance.
        """
        sent, _, _ = _announce(env, is_flag=True,
                              admin_instance_id=env.suspect.instance_id)

        assert 'https://plain-host.test/inbox' not in sent

    def test_a_report_reaches_the_moderators_host(self, env):
        sent, _, _ = _announce(env, is_flag=True,
                              admin_instance_id=env.suspect.instance_id)

        assert 'https://mod-host.test/inbox' in sent

    def test_a_report_reaches_the_reported_authors_host(self, env):
        """The suspect's own admins are told of a report against their user."""
        sent, _, _ = _announce(env, is_flag=True,
                              admin_instance_id=env.suspect.instance_id)

        assert 'https://suspect-host.test/inbox' in sent

    def test_an_ordinary_activity_reaches_all_three(self, env):
        """The control: sending reports nowhere would pass the tests above."""
        sent, _, _ = _announce(env)

        assert 'https://plain-host.test/inbox' in sent
        assert 'https://mod-host.test/inbox' in sent
        assert 'https://suspect-host.test/inbox' in sent

    def test_a_local_admin_instance_is_not_appended(self, env):
        """Appending the local instance would send the community's Announce to its own inbox."""
        sent, _, _ = _announce(env, is_flag=True, admin_instance_id=1)

        assert f'https://{HOST}/inbox' not in sent
        assert sorted(sent) == ['https://mod-host.test/inbox']

    def test_an_admin_instance_that_already_hosts_a_moderator_is_not_doubled(
            self, env):
        """The suspect's host is often a moderator's host too."""
        sent, _, _ = _announce(env, is_flag=True,
                              admin_instance_id=env.moderator.instance_id)

        assert sent.count('https://mod-host.test/inbox') == 1
        assert sorted(sent) == ['https://mod-host.test/inbox']

    def test_an_admin_instance_id_naming_no_instance_is_not_appended(self, env):
        """A None in the list would not crash, only be skipped, so `_announce` checks the list for one."""
        sent, _, _ = _announce(env, is_flag=True, admin_instance_id=999999)

        assert sorted(sent) == ['https://mod-host.test/inbox']


class TestTheRecipientFilter:
    def test_the_creators_own_instance_is_skipped(self, env):
        """The host that sent the activity already has it."""
        sent, _, _ = _announce(env)

        assert 'https://creator-host.test/inbox' not in sent

    def test_an_instance_with_no_inbox_is_skipped(self, env):
        env.plain_host.inbox = None
        db.session.commit()

        sent, _, _ = _announce(env)

        assert sorted(sent) == ['https://mod-host.test/inbox',
                                'https://suspect-host.test/inbox']

    def test_a_defederated_instance_is_skipped(self, env):
        """`instance_banned` is given the inbox url here and reduces it to a domain itself."""
        sent, _, _ = _announce(env,
                               banned_inboxes={'https://plain-host.test/inbox'})

        assert 'https://plain-host.test/inbox' not in sent
        assert 'https://mod-host.test/inbox' in sent

    def test_an_instance_that_is_gone_forever_is_skipped(self, env):
        """Both `following_instances` and `online()` refuse such an instance. Each is asked by itself, as the send alone
        cannot show that one of them stopped."""
        env.plain_host.gone_forever = True
        db.session.commit()

        sent, _, _ = _announce(env)

        assert 'https://plain-host.test/inbox' not in sent
        assert 'https://mod-host.test/inbox' in sent
        assert env.plain_host not in env.community.following_instances(include_dormant=True)
        assert not env.plain_host.online()

    def test_a_dormant_instance_is_in_the_list_and_skipped_by_online(self, env):
        """Dormant hosts are listed so that one can be woken; `online()` still keeps this one out of the send."""
        env.plain_host.dormant = True
        env.plain_host.start_trying_again = None
        db.session.commit()

        sent, _, _ = _announce(env)

        assert 'https://plain-host.test/inbox' not in sent

    def test_a_dormant_instance_whose_wait_has_passed_is_woken_and_sent_to(self, env):
        """`awaken_dormant_instance` runs before `online()`, so the host gets this activity, not only the next."""
        from app.models import utcnow
        from datetime import timedelta
        env.plain_host.dormant = True
        env.plain_host.gone_forever = False
        env.plain_host.start_trying_again = utcnow() - timedelta(days=1)
        db.session.commit()

        sent, _, _ = _announce(env)

        assert 'https://plain-host.test/inbox' in sent
        assert db.session.get(Instance, env.plain_host.id).dormant is False


class TestHowItIsSent:
    def _vote(self):
        return {'@context': ['https://www.w3.org/ns/activitystreams'],
                'id': 'https://creator-host.test/activities/2', 'type': 'Like',
                'actor': 'https://creator-host.test/u/acreator',
                'object': 'https://test.piefed.local/p/1'}

    def test_a_batchable_activity_to_a_piefed_host_is_queued_not_sent(self, env):
        """PieFed and Pylova hosts read batches, so an `ActivityBatch` row is written instead."""
        env.plain_host.software = 'piefed'
        db.session.commit()

        sent, _, _ = _announce(env, can_batch=True)

        assert 'https://plain-host.test/inbox' not in sent
        queued = ActivityBatch.query.filter_by(instance_id=env.plain_host.id).all()
        assert len(queued) == 1
        assert queued[0].community_id == env.community.id

    def test_pylova_batches_as_well(self, env):
        env.plain_host.software = 'pylova'
        db.session.commit()

        sent, _, _ = _announce(env, can_batch=True)

        assert 'https://plain-host.test/inbox' not in sent
        assert ActivityBatch.query.filter_by(
            instance_id=env.plain_host.id).count() == 1

    def test_another_software_is_sent_to_even_when_batching_is_allowed(self, env):
        """Lemmy cannot read a batch."""
        assert env.plain_host.software == 'lemmy'

        sent, _, _ = _announce(env, can_batch=True)

        assert 'https://plain-host.test/inbox' in sent
        assert ActivityBatch.query.count() == 0

    def test_a_piefed_host_is_sent_to_when_batching_is_not_allowed(self, env):
        env.plain_host.software = 'piefed'
        db.session.commit()

        sent, _, _ = _announce(env, can_batch=False)

        assert 'https://plain-host.test/inbox' in sent
        assert ActivityBatch.query.count() == 0

    def test_a_vote_goes_through_the_notif_server_when_one_is_configured(
            self, env, monkeypatch):
        """The signed requests are published to Redis in one message. That service does not retry, which is
        acceptable for a vote.
        """
        from flask import current_app
        monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', 'notifs.test')

        sent, async_calls, published = _announce(env, activity=self._vote())

        assert sent == []
        assert sorted(async_calls) == ['https://mod-host.test/inbox',
                                       'https://plain-host.test/inbox',
                                       'https://suspect-host.test/inbox']
        assert len(published) == 1
        channel, body = published[0]
        assert channel == 'http_posts:activity'
        assert sorted(body['urls']) == sorted(async_calls)

    def test_a_non_vote_is_sent_directly_even_with_a_notif_server(self, env,
                                                                monkeypatch):
        from flask import current_app
        monkeypatch.setitem(current_app.config, 'NOTIF_SERVER', 'notifs.test')

        sent, async_calls, published = _announce(env)

        assert async_calls == []
        assert published == []
        assert 'https://mod-host.test/inbox' in sent

    def test_a_vote_is_sent_directly_when_no_notif_server_is_configured(self, env):
        sent, async_calls, published = _announce(env, activity=self._vote())

        assert async_calls == []
        assert published == []
        assert 'https://mod-host.test/inbox' in sent


class TestTheAnnounceItself:
    def _captured(self, env, activity):
        from app.activitypub.routes import announce_activity_to_followers
        payloads = []

        with patch('app.activitypub.routes.send_to_remote_instance_fast',
                   side_effect=lambda inbox, key, key_id, payload: payloads.append(payload)), \
                patch('app.activitypub.routes.instance_banned', return_value=False):
            announce_activity_to_followers(env.community, env.creator, activity)
        assert payloads
        return payloads[0]

    def test_an_inner_context_the_envelope_repeats_is_dropped(self, env):
        """The caller's activity must be left as it was."""
        from app.activitypub.signature import default_context
        activity = {'@context': default_context(),
                    'id': 'https://creator-host.test/activities/3',
                    'type': 'Create', 'actor': 'https://creator-host.test/u/acreator',
                    'object': {'id': 'https://creator-host.test/p/2', 'type': 'Page'}}

        announce = self._captured(env, activity)

        assert '@context' not in announce['object']
        assert announce['@context'] == default_context()
        assert activity['@context'] == default_context()

    @pytest.mark.parametrize('context', [
        ['https://www.w3.org/ns/activitystreams'],
        ['https://www.w3.org/ns/activitystreams',
         {'toot': 'http://joinmastodon.org/ns#', 'sensitive': 'as:sensitive', 'Hashtag': 'as:Hashtag'}],
    ])
    def test_an_inner_context_of_its_own_is_kept(self, env, context):
        """An embedded context is legal (JSON-LD 1.1 §4.1) and may define the activity's extension terms, which
        the envelope's context does not. Plain-JSON peers ignore the key.
        """
        from app.activitypub.signature import default_context
        activity = {'@context': context, 'id': 'https://creator-host.test/activities/3',
                    'type': 'Create', 'actor': 'https://creator-host.test/u/acreator',
                    'object': {'id': 'https://creator-host.test/p/2', 'type': 'Note', 'sensitive': False}}

        announce = self._captured(env, activity)

        assert announce['object']['@context'] == context
        assert announce['@context'] == default_context()

    def test_an_activity_with_no_context_is_announced_unchanged(self, env):
        activity = {'id': 'https://creator-host.test/activities/4', 'type': 'Create',
                    'actor': 'https://creator-host.test/u/acreator',
                    'object': {'id': 'https://creator-host.test/p/3'}}

        announce = self._captured(env, activity)

        assert announce['object'] == activity

    def test_the_envelope_names_the_community_as_the_actor(self, env):
        """Peers check the signature against the actor, and it is the community that relays."""
        announce = self._captured(env, {'id': 'x', 'type': 'Create', 'object': {}})

        assert announce['actor'] == env.community.public_url()
        assert announce['type'] == 'Announce'
        assert announce['to'] == ['https://www.w3.org/ns/activitystreams#Public']
        assert announce['cc'] == [f'{env.community.public_url()}/followers']
        assert announce['id'].startswith(
            'https://test.piefed.local/activities/announce/')


def test_the_announce_carries_no_blind_addressing_and_leaves_the_callers_activity_alone(env):
    """AS2 §7: bto and bcc are removed before delivery. A peer's activity may carry them, and every follower
    instance would see who was blind-copied.
    """
    activity = {'id': 'https://creator-host.test/activities/2', 'type': 'Create',
                'actor': 'https://creator-host.test/u/acreator', 'bcc': ['https://x.test/u/hidden'],
                'object': {'id': 'https://creator-host.test/p/2', 'type': 'Page', 'bto': ['https://x.test/u/hidden']}}
    payloads = []
    with patch('app.activitypub.routes.send_to_remote_instance_fast',
               side_effect=lambda inbox, private_key, key_id, payload: payloads.append(payload)), \
            patch('app.activitypub.routes.instance_banned', return_value=False):
        announce_activity_to_followers(env.community, env.creator, activity)

    assert payloads
    for payload in payloads:
        assert 'bcc' not in payload['object'] and 'bto' not in payload['object']['object']
        assert payload['object']['object']['id'] == 'https://creator-host.test/p/2'
    assert activity['bcc'] and activity['object']['bto']  # the caller's dict is untouched
