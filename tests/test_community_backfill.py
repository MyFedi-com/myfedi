"""Filling in a community this instance has just heard of.

Sub-project 87 slice B -- `retrieve_mods_and_backfill` in
`app/community/util.py`. It runs as a Celery task after
`search_for_community` creates a remote community, and everything it reads is
JSON another instance sent. Two defects, both measured:

* a moderators collection with no `type` key was `KeyError: 'type'`, though
  the very next clause membership-tests `orderedItems` (D1259);
* and in the PeerTube and Guppe branch, an outbox entry with no `object` was
  `KeyError: 'object'`, though the branch below it membership-tests the same
  key. One malformed entry stopped the whole backfill (D1260).

Both killed the task, so the community existed with nothing in it and the
failure was a traceback in a worker log.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.community.backfill import BACKFILL_NO_OUTBOX, BACKFILL_UNREADABLE, retrieve_mods_and_backfill
from app.models import Community, CommunityMember, Post, Site
from tests.factories import make_community, make_instance, make_user

MODS_URL = 'https://remote.test/c/faraway/moderators'
OUTBOX_URL = 'https://remote.test/c/faraway/outbox'


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('faraway', host='remote.test')
    community.ap_id = 'faraway@remote.test'
    community.ap_moderators_url = MODS_URL
    community.ap_outbox_url = OUTBOX_URL
    db.session.commit()
    return SimpleNamespace(community=community, baseline=api_baseline)


def backfill(community, answers):
    """Run the task with `remote_object_to_json` answering from `answers`; answer its outcome and the urls it
    fetched, in order."""
    def fake(url, *args, **kwargs):
        return answers.get(url)

    with patch('app.community.backfill.remote_object_to_json', side_effect=fake) as fetch:
        outcome = retrieve_mods_and_backfill(community.id, 'remote.test', 'faraway')
    return SimpleNamespace(outcome=outcome, fetched=[c.args[0] for c in fetch.call_args_list])


def moderators(community):
    return CommunityMember.query.filter_by(community_id=community.id, is_moderator=True).count()


def posts(community):
    return Post.query.filter_by(community_id=community.id).count()


EMPTY_MODS = {'type': 'OrderedCollection', 'orderedItems': []}


class TestWhatTheRemoteSaysAboutItsModerators:
    """Each of these reaches the outbox afterwards: the moderators step is not what ends the task."""

    def test_a_collection_with_no_type_at_all(self, env):
        """D1259. This was `KeyError: 'type'`, and it killed the task."""
        run = backfill(env.community, {MODS_URL: {'orderedItems': []},
                                       OUTBOX_URL: None})
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert run.outcome == BACKFILL_UNREADABLE
        assert moderators(env.community) == 0

    def test_a_collection_that_is_not_one(self, env):
        run = backfill(env.community, {MODS_URL: {'type': 'Person'},
                                       OUTBOX_URL: None})
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert moderators(env.community) == 0

    def test_a_moderators_url_that_answers_nothing(self, env):
        run = backfill(env.community, {MODS_URL: None, OUTBOX_URL: None})
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert moderators(env.community) == 0

    def test_an_empty_collection(self, env):
        run = backfill(env.community, {MODS_URL: EMPTY_MODS, OUTBOX_URL: None})
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert moderators(env.community) == 0

    def test_a_community_that_names_no_moderators_url(self, env):
        env.community.ap_moderators_url = None
        db.session.commit()
        run = backfill(env.community, {OUTBOX_URL: None})
        assert run.fetched == [OUTBOX_URL]
        assert run.outcome == BACKFILL_UNREADABLE

    def test_a_community_nobody_holds(self, env):
        """The task is queued with an id; by the time it runs the row may be
        gone. Nothing is fetched for it."""
        run = backfill(type('_', (), {'id': 999999})(), {})
        assert run.fetched == []
        assert run.outcome is None


class TestWhatTheRemoteSaysAboutItsPosts:
    def test_an_outbox_with_no_type(self, env):
        run = backfill(env.community, {MODS_URL: EMPTY_MODS,
                                       OUTBOX_URL: {'orderedItems': []}})
        assert run.outcome is None
        assert posts(env.community) == 0

    def test_an_outbox_that_says_it_is_empty(self, env):
        run = backfill(env.community, {MODS_URL: EMPTY_MODS,
                                       OUTBOX_URL: {'type': 'OrderedCollection',
                                                    'totalItems': 0,
                                                    'orderedItems': []}})
        assert run.outcome is None
        assert posts(env.community) == 0

    def test_an_outbox_that_answers_nothing(self, env):
        run = backfill(env.community, {MODS_URL: EMPTY_MODS, OUTBOX_URL: None})
        assert run.outcome == BACKFILL_UNREADABLE

    def test_an_outbox_whose_entries_carry_no_object(self, env):
        run = backfill(env.community,
                       {MODS_URL: EMPTY_MODS,
                        OUTBOX_URL: {'type': 'OrderedCollection',
                                     'orderedItems': [{'type': 'Announce'}]}})
        assert run.outcome is None
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert posts(env.community) == 0

    def test_a_paginated_outbox_whose_first_page_answers_nothing(self, env):
        page = 'https://remote.test/c/faraway/outbox?page=1'
        run = backfill(env.community,
                       {MODS_URL: EMPTY_MODS,
                        OUTBOX_URL: {'type': 'OrderedCollection', 'first': page},
                        page: None})
        assert run.fetched == [MODS_URL, OUTBOX_URL, page]
        assert run.outcome == BACKFILL_UNREADABLE

    def test_a_community_that_names_no_outbox(self, env):
        env.community.ap_outbox_url = None
        db.session.commit()
        run = backfill(env.community, {MODS_URL: EMPTY_MODS})
        assert run.fetched == [MODS_URL]
        assert run.outcome == BACKFILL_NO_OUTBOX


class TestAPeertubeChannel:
    """PeerTube and Guppe send a different outbox shape, and the branch that
    reads it is the one that skipped the membership test."""

    @pytest.fixture
    def channel(self, env):
        env.community.ap_profile_id = \
            'https://remote.test/video-channels/faraway'
        db.session.commit()
        return env.community

    def test_an_entry_with_no_object(self, env, channel):
        """D1260. One malformed entry was `KeyError: 'object'` and stopped the
        whole backfill."""
        run = backfill(channel,
                       {MODS_URL: EMPTY_MODS,
                        OUTBOX_URL: {'type': 'OrderedCollection',
                                     'orderedItems': [{'type': 'Announce'}]}})
        assert run.fetched == [MODS_URL, OUTBOX_URL]
        assert run.outcome is None
        db.session.refresh(channel)    # the task wrote through a session of its own
        assert channel.restricted_to_mods is True

    def test_a_good_entry_beside_a_malformed_one(self, env, channel):
        """The malformed entry is skipped, not fatal: the good entry after it is still fetched."""
        run = backfill(channel,
                       {MODS_URL: EMPTY_MODS,
                        OUTBOX_URL: {'type': 'OrderedCollection',
                                     'orderedItems': [{'type': 'Announce'},
                                                      {'type': 'Announce',
                                                       'object':
                                                       'https://remote.test/v/1'}]},
                        'https://remote.test/v/1': None})
        assert run.fetched == [MODS_URL, OUTBOX_URL, 'https://remote.test/v/1']
        assert run.outcome is None


class TestOneEntryThatBreaksTheSession:
    """The primary domain, 2026-10-05: a PeerTube video whose announce id outgrew its column failed at flush inside
    create_post, which swallowed the error and returned None. The session was left needing a rollback, so the next
    entry's first query raised PendingRollbackError and ended the whole backfill with nothing stored."""

    def test_the_next_entry_is_still_processed(self, env):
        author = make_user(make_instance('remote.test', software='lemmy'), 'a', local=False)
        entries = [{'type': 'Create', 'id': f'https://remote.test/activities/{n}',
                    'object': {'id': f'https://remote.test/p/{n}', 'type': 'Page', 'attributedTo': 'https://remote.test/u/a'}}
                   for n in (1, 2)]
        created = []

        def create_post(store, community, request_json, user, announce_id=None, backfill=False):
            created.append(request_json['id'])
            if len(created) == 1:   # a failed flush, swallowed, as create_post does
                # a user that does not exist: the flush fails on the foreign key
                db.session.add(CommunityMember(community_id=env.community.id, user_id=2_000_000_000))
                try:
                    db.session.flush()
                except Exception:
                    pass
            return None

        with patch('app.community.backfill.create_post', side_effect=create_post), \
                patch('app.community.backfill.find_actor_or_create', return_value=author), \
                patch('app.community.backfill.can_create_post', return_value=True):
            backfill(env.community, {MODS_URL: EMPTY_MODS,
                                     OUTBOX_URL: {'type': 'OrderedCollection', 'orderedItems': entries}})

        assert created == ['https://remote.test/activities/1', 'https://remote.test/activities/2']
