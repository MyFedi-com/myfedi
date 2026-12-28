"""Branches of app/api/alpha/views.py: unread counts from the times a list endpoint hands over, a detached user's extra
fields, the comment and conversation report views, the list of federated instances, and a user's moderated communities.
"""
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import (AllowedInstances, BannedInstances, Instance, Report, Site, User,
                        utcnow)
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.site = db.session.get(Site, 1)
    g.admin_ids = []
    community = make_community('probeland')
    author = make_user(None, 'tailauthor', local=True)
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/t/1')
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author, post=post)


class TestTheInteractedAtBatch:
    """`post_view` counts the comments since the viewer last saw the post. A list endpoint reads those times for all
    its posts at once and passes them as `interacted_at`; without it the view runs a query per post.
    """

    def _view(self, env, **kwargs):
        from app.api.alpha.views import post_view

        return post_view(env.post, variant=2, user_id=env.author.id, **kwargs)

    def test_a_supplied_time_is_used_instead_of_a_query(self, env):
        """The reply is older than the time given, so nothing is unread. The query would have found no time at all."""
        make_post_reply(env.post, env.author, 'an old reply')
        db.session.commit()
        later = utcnow() + __import__('datetime').timedelta(days=1)

        view = self._view(env, interacted_at={env.post.id: later})

        assert view['unread_comments'] == 0

    def test_a_post_missing_from_the_dict_falls_back_to_a_day_ago(self, env):
        """A post the batch did not cover counts from yesterday. A null time would match nothing."""
        make_post_reply(env.post, env.author, 'a fresh reply')
        db.session.commit()

        view = self._view(env, interacted_at={})

        assert view['unread_comments'] == 1

    def test_the_two_paths_agree_for_a_post_with_no_replies(self, env):
        with_dict = self._view(env, interacted_at={})
        without = self._view(env)

        assert with_dict['unread_comments'] == without['unread_comments'] == 0


class TestADetachedUsersExtraFields:
    """Archived replies are shown with temporary User objects that are not in the session. `User.extra_fields` is a
    dynamic relationship, which answers such an object with nothing and a warning instead of raising, so the view reads
    the fields from the session's own copy of the author.
    """

    @pytest.fixture
    def detached(self, env):
        """A user expunged from the session, with its loaded columns intact, and its id.

        It is not expired as well: memoized helpers build their cache key from `repr(user)`, which reads columns.
        """
        from app.models import UserExtraField

        user = make_user(None, 'detachable', local=True)
        db.session.add(UserExtraField(user_id=user.id, label='site',
                                      text='https://example.test'))
        db.session.commit()
        user_id = user.id
        db.session.expunge(user)
        return user, user_id

    def test_a_detached_users_fields_are_read_from_the_attached_row(self, detached):
        """The suite allows no warnings, so the SAWarning would fail this too."""
        from app.api.alpha.views import user_view

        user, user_id = detached

        view = user_view(user, variant=1)

        assert view['id'] == user_id
        assert [f['label'] for f in view['extra_fields']] == ['site']

    def test_an_attached_user_gets_them(self, env):
        from app.api.alpha.views import user_view
        from app.models import UserExtraField

        user = make_user(None, 'attached', local=True)
        db.session.add(UserExtraField(user_id=user.id, label='home',
                                      text='https://home.example'))
        db.session.commit()

        view = user_view(user, variant=1)

        assert [f['label'] for f in view['extra_fields']] == ['home']

    def test_only_four_are_served(self, env):
        from app.api.alpha.views import user_view
        from app.models import UserExtraField

        user = make_user(None, 'manyfields', local=True)
        for n in range(6):
            db.session.add(UserExtraField(user_id=user.id, label=f'f{n}', text=str(n)))
        db.session.commit()

        assert len(user_view(user, variant=1)['extra_fields']) == 4


def test_a_reply_report_carries_its_description(env):
    """The description is what the reporter typed beyond the canned reason."""
    from app.api.alpha.views import reply_report_view

    reply = make_post_reply(env.post, env.author, 'a reply')
    db.session.commit()
    # suspect_user_id is the comment's author. Every report the app writes sets it, and the view cannot do without it.
    with_text = Report(reasons='spam', description='they keep doing it', type=2,
                       reporter_id=env.author.id, suspect_user_id=env.author.id,
                       suspect_post_reply_id=reply.id,
                       in_community_id=env.community.id, created_at=utcnow())
    without = Report(reasons='spam', type=2, reporter_id=env.author.id,
                     suspect_user_id=env.author.id,
                     suspect_post_reply_id=reply.id, in_community_id=env.community.id,
                     created_at=utcnow())
    db.session.add_all([with_text, without])
    db.session.commit()

    served = reply_report_view(with_text, reply.id, env.author.id)
    bare = reply_report_view(without, reply.id, env.author.id)
    # variant 1 wraps the report in a comment_report_view envelope
    assert served['comment_report_view']['comment_report']['description'] == \
        'they keep doing it'
    assert 'description' not in bare['comment_report_view']['comment_report']


def test_a_conversation_report_variant_one_returns_before_loading_the_conversation(env):
    """Variant 1 is the summary for the report list: the report's own fields, returned before the conversation is
    loaded.
    """
    from app.api.alpha.views import conversation_report_view

    from app.models import Conversation

    conversation = Conversation(user_id=env.author.id)
    db.session.add(conversation)
    db.session.commit()
    report = Report(reasons='abuse', description='rude', type=4,
                    reporter_id=env.author.id, suspect_conversation_id=conversation.id,
                    created_at=utcnow())
    db.session.add(report)
    db.session.commit()

    v1 = conversation_report_view(report, variant=1)

    assert v1['reason'] == 'abuse'
    assert v1['description'] == 'rude'
    assert 'conversation' not in v1


def test_a_conversation_report_can_be_named_by_its_id(env):
    from app.api.alpha.views import conversation_report_view

    from app.models import Conversation

    conversation = Conversation(user_id=env.author.id)
    db.session.add(conversation)
    db.session.commit()
    report = Report(reasons='abuse', type=4, reporter_id=env.author.id, suspect_conversation_id=conversation.id,
                    created_at=utcnow())
    db.session.add(report)
    db.session.commit()

    assert conversation_report_view(report.id, variant=1) == conversation_report_view(report, variant=1)


class TestTheFederatedInstancesView:
    """One document holds three lists: every known instance, the allowed ones and the banned ones."""

    def test_an_allowed_instance_is_listed_and_a_banned_one_is_not_linked(self, env):
        """An instance on the blocklist appears under "blocked" and not under "linked"."""
        from app.api.alpha.views import federated_instances_view

        peer = make_instance('peer.example', software='lemmy')
        peer.version = '0.19.3'
        make_instance('blocked.example', software='lemmy')
        db.session.add_all([AllowedInstances(domain='peer.example'),
                            BannedInstances(domain='blocked.example')])
        db.session.commit()

        view = federated_instances_view()['federated_instances']

        assert [i['domain'] for i in view['allowed']] == ['peer.example']
        assert [i['domain'] for i in view['blocked']] == ['blocked.example']
        linked = [i['domain'] for i in view['linked']]
        assert 'peer.example' in linked
        assert 'blocked.example' not in linked

    def test_a_version_is_served_when_the_instance_reports_one(self, env):
        from app.api.alpha.views import federated_instances_view

        peer = make_instance('versioned.example', software='piefed')
        peer.version = '1.2.3'
        db.session.commit()

        entry = next(i for i in federated_instances_view()['federated_instances']['linked']
                     if i['domain'] == 'versioned.example')

        assert entry['software'] == 'piefed'
        assert entry['version'] == '1.2.3'

    def test_an_instance_with_no_version_omits_the_key(self, env):
        from app.api.alpha.views import federated_instances_view

        make_instance('bare.example')
        db.session.commit()

        entry = next(i for i in federated_instances_view()['federated_instances']['linked']
                     if i['domain'] == 'bare.example')

        assert 'version' not in entry


def test_the_modlist_for_no_user_is_empty(env):
    """An anonymous caller has no id to look up."""
    from app.api.alpha.views import cached_modlist_for_user

    assert cached_modlist_for_user(None) == []


def test_the_modlist_for_a_real_user_is_computed_separately(env):
    """The author moderates one community and is a plain member of another, which is left out."""
    from app.api.alpha.views import cached_modlist_for_user

    moderated = make_community('modland')
    make_community_member(env.author, moderated, is_moderator=True)
    stranger = make_user(None, 'nobodysmod', local=True)

    modlist = cached_modlist_for_user(env.author)

    assert [(entry['community']['id'], entry['moderator']['id']) for entry in modlist] == [
        (moderated.id, env.author.id)]
    assert cached_modlist_for_user(stranger) == []
