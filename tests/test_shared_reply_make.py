"""Creating a reply with `make_reply` and editing one with `edit_reply`, through the API and web arms, including the
refusals `make_reply` passes on from `new_reply`.

Ids matter here. User 1 is always an admin, and `_seed_for_reply` makes the reply's author first, so a test about the
author's permissions calls `_burn_a_seed()` before it. A test that gets as far as creating a reply calls
`_clear_creation_guards()`.
"""

import pytest
from datetime import datetime, timedelta
from types import SimpleNamespace

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import Language, PostReply, PostReplyValidationError
from app.shared.reply import edit_reply, make_reply
from tests.factories import (staff_role, 
    bearer, make_community, make_community_member, make_instance, make_post,
    make_post_reply, make_site, make_user, web_ctx,
)


def _seed_for_reply(*, private=True, community_name='replies'):
    """Two local users, `author` who wrote the post and its one reply, and `actor` who wrote neither.

    Unused communities and a post are made first so that the community, post and author ids differ; with equal ids, code
    that passed the wrong one would still work. A private community keeps the eager federation tasks from sending
    anything, and both users are its members, or they could not comment there.
    """
    instance = make_instance('local.example', software='piefed')
    author = make_user(instance, 'author', local=True)
    actor = make_user(instance, 'actor', local=True)
    make_community('sequence-burner-one')
    make_community('sequence-burner-two')
    community = make_community(community_name)
    community.private = private
    db.session.commit()
    if private:
        make_community_member(author, community)
        make_community_member(actor, community)
    make_post(community, author, 'https://local.example/burner')
    post = make_post(community, author, 'https://local.example/p/1')
    reply = make_post_reply(post, author)
    db.session.commit()
    assert len({community.id, post.id, author.id}) == 3, (
        'D533: seeded ids collided again -- a wrong-object-right-id mutation '
        'would be invisible'
    )
    return SimpleNamespace(instance=instance, author=author, actor=actor,
                           community=community, post=post, reply=reply)


def make_moderator(s, user=None):
    """Make `user` (default `s.actor`) a moderator of `s.community`."""
    return make_community_member(user or s.actor, s.community, is_moderator=True)


def _clear_creation_guards(user):
    """Let `user` get as far as a real `new_reply` call.

    `can_create_post_reply` refuses a local user with no private key, but only checks that there is one, so a
    placeholder saves generating a keypair. The Site row holds the blocked phrases that `new_reply` checks.
    """
    user.private_key = 'test-key-not-a-real-pem'
    db.session.commit()
    make_site()


def _burn_a_seed():
    """Make one throwaway set of rows, so that the next `_seed_for_reply` author isn't user 1, who is always an admin.

    It makes as many users, communities and posts as `_seed_for_reply` does. Another ratio, such as one spare user,
    would make that function's ids collide.
    """
    instance = make_instance('id-burner.example')
    author = make_user(instance, 'id-burner-author', local=True)
    make_user(instance, 'id-burner-actor', local=True)
    make_community('id-burner-sequence-one')
    make_community('id-burner-sequence-two')
    community = make_community('id-burner-community')
    db.session.commit()
    make_post(community, author, 'https://id-burner.example/burner')
    make_post(community, author, 'https://id-burner.example/p/1')
    db.session.commit()


class TestEditReply:
    """Editing a reply: what is written, who may edit, and who may change `distinguished`."""

    def test_the_api_arm_edits_the_body_and_returns_the_pair(self, db_session):
        """`notify_author` starts False because the column defaults to True, which would hide a missing write."""
        s = _seed_for_reply()
        s.reply.notify_author = False
        db.session.commit()
        payload = {'body': 'edited through the api', 'notify_author': True,
                   'language_id': None, 'distinguished': False}

        user_id, reply = edit_reply(payload, s.reply, s.post, SRC_API,
                                    auth=bearer(s.author))

        assert user_id == s.author.id
        db.session.refresh(s.reply)
        assert 'edited through the api' in s.reply.body
        assert s.reply.edited_at is not None
        assert s.reply.notify_author is True

    def test_the_web_arm_reads_the_form_and_returns_none(self, db_session, app):
        """`notify_author` and `language_id` start from other values than the form sends, so a missing write shows."""
        from flask import get_flashed_messages
        s = _seed_for_reply()
        language = Language(code='en', name='English')
        db.session.add(language)
        s.reply.notify_author = False
        db.session.commit()
        form = SimpleNamespace(
            body=SimpleNamespace(data='edited through the web'),
            notify_author=SimpleNamespace(data=True),
            language_id=SimpleNamespace(data=language.id),
            distinguished=SimpleNamespace(data=False),
        )

        with web_ctx(app, s.author):
            result = edit_reply(form, s.reply, s.post, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert result is None
        assert 'Your changes have been saved.' in messages
        db.session.refresh(s.reply)
        assert 'edited through the web' in s.reply.body
        assert s.reply.notify_author is True
        assert s.reply.language_id == language.id

    def test_editing_writes_all_six_attributes_not_just_body(self, db_session):
        """Covers the writes the first test leaves out: `body_html`, the community's `last_active` and `language_id`.
        `last_active` starts decades back, so the check doesn't depend on clock resolution.
        """
        s = _seed_for_reply()
        language = Language(code='en', name='English')
        db.session.add(language)
        sentinel = datetime(2000, 1, 1)
        s.community.last_active = sentinel
        db.session.commit()
        payload = {'body': 'zzyzx marks the six', 'notify_author': True,
                   'language_id': language.id, 'distinguished': False}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        db.session.refresh(s.community)
        assert 'zzyzx marks the six' in s.reply.body_html
        assert s.community.last_active > sentinel + timedelta(days=365)
        assert s.reply.language_id == language.id

    def test_a_moderator_may_distinguish_through_the_api(self, db_session):
        """`_burn_a_seed()` keeps the author from being an admin, so the moderator row is what allows this."""
        _burn_a_seed()
        s = _seed_for_reply()
        make_moderator(s, user=s.author)
        s.reply.distinguished = False
        db.session.commit()
        payload = {'body': 'body', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert s.reply.distinguished is True

    def test_undistinguishing_takes_the_second_disjunct(self, db_session):
        _burn_a_seed()
        s = _seed_for_reply()
        make_moderator(s, user=s.author)
        s.reply.distinguished = True
        db.session.commit()
        payload = {'body': 'body', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert s.reply.distinguished is False

    def test_a_non_moderator_changing_distinguished_is_ignored_by_the_api(self, db_session):
        """The rest of the edit is saved and the stored value is kept."""
        _burn_a_seed()
        s = _seed_for_reply()
        s.reply.distinguished = False
        db.session.commit()
        payload = {'body': 'saved anyway', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert 'saved anyway' in s.reply.body
        assert s.reply.distinguished is False

    def test_leaving_distinguished_unchanged_skips_the_moderator_check(self, db_session):
        _burn_a_seed()
        s = _seed_for_reply()
        s.reply.distinguished = False
        db.session.commit()
        payload = {'body': 'saved fine', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert 'saved fine' in s.reply.body

    def test_leaving_an_already_distinguished_reply_distinguished_is_allowed(self, db_session):
        _burn_a_seed()
        s = _seed_for_reply()
        s.reply.distinguished = True
        db.session.commit()
        payload = {'body': 'still distinguished', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert 'still distinguished' in s.reply.body
        assert s.reply.distinguished is True

    def test_a_non_moderator_undistinguishing_is_ignored_by_the_api(self, db_session):
        _burn_a_seed()
        s = _seed_for_reply()
        s.reply.distinguished = True
        db.session.commit()
        payload = {'body': 'saved anyway', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert 'saved anyway' in s.reply.body
        assert s.reply.distinguished is True

    def test_a_staff_author_may_distinguish_their_own_reply(self, db_session):
        """Staff may distinguish their own reply without moderating the community. The author must not be user 1, an
        admin.
        """
        from app.models import Role, role_grant
        _burn_a_seed()
        s = _seed_for_reply()
        role = staff_role()
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=s.author.id,
                                                     role_id=role.id))
        s.reply.distinguished = False
        db.session.commit()
        assert s.author.id != 1, 'the id-1 admin shortcut would decide instead'
        payload = {'body': 'staff speaking', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert s.reply.distinguished is True

    def test_an_admin_author_may_distinguish_their_own_reply(self, db_session):
        """The Admin role is what allows this, so the author must not be user 1, who is an admin without it."""
        from app.models import Role, role_grant
        _burn_a_seed()
        s = _seed_for_reply()
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=s.author.id,
                                                     role_id=role.id))
        s.reply.distinguished = False
        db.session.commit()
        assert s.author.id != 1, 'the id-1 shortcut would make the role row moot'
        payload = {'body': 'admin speaking', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.author))

        db.session.refresh(s.reply)
        assert s.reply.distinguished is True

    def test_a_user_who_is_not_the_author_cannot_edit_through_the_api(self, db_session):
        """Without the ownership check any valid token could rewrite any reply. The unchanged body shows that nothing
        was written before the refusal.
        """
        s = _seed_for_reply()
        original_body = s.reply.body
        payload = {'body': 'hijacked', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='incorrect_login'):
            edit_reply(payload, s.reply, s.post, SRC_API, auth=bearer(s.actor))

        db.session.refresh(s.reply)
        assert s.reply.body == original_body

    def test_the_author_of_a_reply_on_someone_elses_post_may_edit_it(self, db_session):
        """The token is matched against the reply's author and not the post's, who are the same user in the seeded rows.
        """
        s = _seed_for_reply()
        actors_reply = make_post_reply(s.post, s.actor, 'the actor said this')
        db.session.commit()
        assert actors_reply.user_id != s.post.user_id, (
            'this test needs the reply author and the post author to differ, '
            'or the id_match operand swap is invisible'
        )
        payload = {'body': 'the actor revised it', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        user_id, reply = edit_reply(payload, actors_reply, s.post, SRC_API,
                                    auth=bearer(s.actor))

        assert user_id == s.actor.id
        db.session.refresh(actors_reply)
        assert 'the actor revised it' in actors_reply.body

    def test_the_federation_task_is_selected_with_the_replys_parent_id(self, db_session):
        """Edits a reply that has a parent, since the seeded one's `parent_id` is None and would match a missing
        argument.
        """
        import app.shared.reply as reply_module
        s = _seed_for_reply()
        child = make_post_reply(s.post, s.author, 'a child reply')
        child.parent_id = s.reply.id
        db.session.commit()
        calls = []
        original = reply_module.task_selector

        def recorder(task_key, **kwargs):
            calls.append((task_key, kwargs.get('reply_id'), kwargs.get('parent_id')))
            return original(task_key, **kwargs)

        reply_module.task_selector = recorder
        try:
            payload = {'body': 'edited child', 'notify_author': False,
                       'language_id': None, 'distinguished': False}
            edit_reply(payload, child, s.post, SRC_API, auth=bearer(s.author))
        finally:
            reply_module.task_selector = original

        assert calls == [('edit_reply', child.id, s.reply.id)]

    def test_the_web_arm_silently_declines_distinguished(self, db_session, app):
        """The saved body shows that the edit wasn't refused as a whole."""
        _burn_a_seed()
        s = _seed_for_reply()
        s.reply.distinguished = False
        db.session.commit()
        form = SimpleNamespace(
            body=SimpleNamespace(data='edited anyway'),
            notify_author=SimpleNamespace(data=False),
            language_id=SimpleNamespace(data=None),
            distinguished=SimpleNamespace(data=True),
        )

        with web_ctx(app, s.author):
            edit_reply(form, s.reply, s.post, SRC_WEB, auth=None)

        db.session.refresh(s.reply)
        assert 'edited anyway' in s.reply.body
        assert s.reply.distinguished is False

    def test_the_web_arm_applies_distinguished_for_a_moderator(self, db_session, app):
        """The control for the test above, which differs only in the author being a moderator."""
        _burn_a_seed()
        s = _seed_for_reply()
        make_moderator(s, user=s.author)
        s.reply.distinguished = False
        db.session.commit()
        form = SimpleNamespace(
            body=SimpleNamespace(data='distinguished through the web'),
            notify_author=SimpleNamespace(data=False),
            language_id=SimpleNamespace(data=None),
            distinguished=SimpleNamespace(data=True),
        )

        with web_ctx(app, s.author):
            edit_reply(form, s.reply, s.post, SRC_WEB, auth=None)

        db.session.refresh(s.reply)
        assert s.reply.distinguished is True


class TestMakeReply:
    """Creating a reply: what is stored, and every refusal on the way."""

    def test_the_api_arm_creates_a_reply_and_returns_the_pair(self, db_session):
        """`notify_author` and `language_id` are sent with values the columns don't default to, so one that isn't passed
        on shows.

        The body's CRLF is what the Markdown conversion rewrites; a single line would come out unchanged. With no
        request there is no IP address, and '' (not None) shows that it was still recorded.
        """
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        language = Language(code='en', name='English')
        db.session.add(language)
        db.session.commit()
        payload = {'body': 'a new reply\r\nsecond line', 'notify_author': False,
                   'language_id': language.id, 'distinguished': False}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        assert user_id == s.actor.id
        assert reply.id is not None
        db.session.refresh(s.actor)
        db.session.refresh(reply)
        assert s.actor.language_id == language.id
        assert s.actor.ip_address == ''
        assert reply.body == 'a new reply  \r\nsecond line'
        assert '<p>' in reply.body_html
        assert reply.notify_author is False
        assert reply.language_id == language.id
        assert reply.answer is False

    def test_the_web_arm_reads_the_form_clears_it_and_flashes(self, db_session, app):
        """The form is emptied after posting, so the stored reply is compared with what was sent."""
        from flask import get_flashed_messages
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        language = Language(code='en', name='English')
        db.session.add(language)
        db.session.commit()
        form = SimpleNamespace(
            body=SimpleNamespace(data='a web reply\r\nsecond line'),
            notify_author=SimpleNamespace(data=False),
            language_id=SimpleNamespace(data=language.id),
            distinguished=SimpleNamespace(data=False),
        )

        with web_ctx(app, s.actor):
            reply = make_reply(form, s.post, None, SRC_WEB, auth=None)
            messages = get_flashed_messages()

        assert reply.id is not None
        assert form.body.data == ''
        assert 'Your comment has been added.' in messages
        db.session.refresh(reply)
        assert reply.body == 'a web reply  \r\nsecond line'
        assert reply.notify_author is False
        assert reply.language_id == language.id
        assert reply.answer is False

    def test_an_ip_banned_user_is_refused(self, db_session, app):
        """An IP ban, and not a banned user: `can_create_post_reply` refuses a banned user with the same message, so
        that would pass without this check. The request is built here because `web_ctx` sets no remote address.
        """
        from app.models import IpBan
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        db.session.add(IpBan(ip_address='203.0.113.5'))
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'ip banned attempt', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with app.test_request_context('/', environ_overrides={'REMOTE_ADDR': '203.0.113.5'}):
            with pytest.raises(Exception, match='not permitted to comment'):
                make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_non_moderator_cannot_distinguish_a_new_reply(self, db_session):
        """The payload asks for True. The actor is user 2, so not an admin."""
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        payload = {'body': 'presumptuous', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.distinguished is False

    def test_a_moderator_keeps_distinguished_on_a_new_reply(self, db_session):
        """The control for the test above."""
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        make_moderator(s)
        payload = {'body': 'entitled', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.distinguished is True

    def test_an_admin_keeps_distinguished_on_a_new_reply(self, db_session):
        """The Admin role is what allows this; the actor is not user 1, who is an admin without it."""
        from app.models import Role, role_grant
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        role = Role(name='Admin', built_in=True)
        db.session.add(role)
        db.session.commit()
        db.session.execute(role_grant.insert().values(user_id=s.actor.id,
                                                     role_id=role.id))
        db.session.commit()
        assert s.actor.id != 1, 'the id-1 shortcut would make the role row moot'
        payload = {'body': 'admin speaking', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.distinguished is True

    def test_a_community_administrator_keeps_distinguished_on_a_new_reply(self, db_session):
        """`make_reply` asks `can_moderate`, which this permission satisfies for someone who moderates nothing here."""
        from app.models import Role, RolePermission, role_grant
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        role = Role(name='community administrator')
        db.session.add(role)
        db.session.commit()
        db.session.add(RolePermission(role_id=role.id, permission='moderate all communities'))
        db.session.execute(role_grant.insert().values(user_id=s.actor.id,
                                                     role_id=role.id))
        db.session.commit()
        payload = {'body': 'speaking for the instance', 'notify_author': False,
                   'language_id': None, 'distinguished': True}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.distinguished is True

    def test_a_payload_without_distinguished_defaults_to_false(self, db_session):
        """Some clients leave the key out. The actor is a moderator, because for anyone else the value is forced to
        False whatever the default was.
        """
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        make_moderator(s)
        payload = {'body': 'no distinguished key at all',
                   'notify_author': False, 'language_id': None}

        user_id, reply = make_reply(payload, s.post, None, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.distinguished is False

    def test_the_web_arm_honours_distinguished_for_a_moderator(self, db_session, app):
        """The actor is a moderator, or the value would be forced to False."""
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        make_moderator(s)
        form = SimpleNamespace(
            body=SimpleNamespace(data='a distinguished web reply'),
            notify_author=SimpleNamespace(data=False),
            language_id=SimpleNamespace(data=None),
            distinguished=SimpleNamespace(data=True),
        )

        with web_ctx(app, s.actor):
            reply = make_reply(form, s.post, None, SRC_WEB, auth=None)

        db.session.refresh(reply)
        assert reply.distinguished is True

    def test_replying_to_a_parent_sets_the_path_and_the_parent_id(self, db_session):
        """The seeded parent has no `path`, so the child is given the path of a top-level reply."""
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        payload = {'body': 'a child reply', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        user_id, reply = make_reply(payload, s.post, s.reply.id, SRC_API,
                                    auth=bearer(s.actor))

        db.session.refresh(reply)
        assert reply.parent_id == s.reply.id
        assert reply.path == [0, reply.id]

    def test_a_blocked_replier_is_refused_by_the_parents_author(self, db_session):
        """The post has the same author, whose block would refuse this too. Only the message tells the two apart."""
        s = _seed_for_reply()
        from app.models import UserBlock
        db.session.add(UserBlock(blocker_id=s.author.id, blocked_id=s.actor.id))
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'blocked', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='parent reply'):
            make_reply(payload, s.post, s.reply.id, SRC_API,
                       auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_replier_on_a_blocked_instance_is_refused_by_the_parents_author(self, db_session):
        """Blocking an instance is a different check from blocking a user. The message shows that the parent's author
        refused and not the post's, who is the same user.
        """
        from app.models import InstanceBlock
        s = _seed_for_reply()
        db.session.add(InstanceBlock(user_id=s.author.id,
                                     instance_id=s.actor.instance_id))
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'blocked instance', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='parent reply'):
            make_reply(payload, s.post, s.reply.id, SRC_API,
                       auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_replier_on_a_blocked_instance_is_refused_by_the_posts_author(self, db_session):
        """With no parent, only the post author's block can refuse."""
        from app.models import InstanceBlock
        s = _seed_for_reply()
        db.session.add(InstanceBlock(user_id=s.author.id,
                                     instance_id=s.actor.instance_id))
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'blocked instance at post level',
                   'notify_author': False, 'language_id': None,
                   'distinguished': False}

        with pytest.raises(Exception, match='parent post'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_locked_parent_cannot_be_replied_to(self, db_session):
        s = _seed_for_reply()
        s.reply.replies_enabled = False
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'locked out', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='cannot be replied to'):
            make_reply(payload, s.post, s.reply.id, SRC_API,
                       auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_blocked_replier_is_refused_by_the_posts_author(self, db_session):
        """With no parent, only the post author's block can refuse."""
        s = _seed_for_reply()
        from app.models import UserBlock
        db.session.add(UserBlock(blocker_id=s.author.id, blocked_id=s.actor.id))
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'blocked at post level', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='parent post'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_user_without_permission_to_comment_is_refused(self, db_session):
        """`ban_comments` is read by `can_create_post_reply` only. A banned user would be refused earlier, by the token
        check.
        """
        s = _seed_for_reply()
        s.actor.ban_comments = True
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'not permitted', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(Exception, match='not permitted to comment'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_the_federation_task_is_selected_with_the_parent_id(self, db_session):
        """Two spare replies are made first, so that the new reply's id differs from the post's and passing the wrong
        one shows.
        """
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        make_post_reply(s.post, s.author, 'reply-id burner one')
        make_post_reply(s.post, s.author, 'reply-id burner two')
        db.session.commit()
        import app.shared.reply as reply_module
        calls = []
        original = reply_module.task_selector

        def recorder(task_key, **kwargs):
            calls.append((task_key, kwargs.get('reply_id'), kwargs.get('parent_id')))
            return original(task_key, **kwargs)

        reply_module.task_selector = recorder
        try:
            payload = {'body': 'federated', 'notify_author': False,
                       'language_id': None, 'distinguished': False}
            user_id, reply = make_reply(payload, s.post, s.reply.id, SRC_API,
                                        auth=bearer(s.actor))
        finally:
            reply_module.task_selector = original

        assert reply.id != s.post.id, 'D533: a wrong-id mutation would be invisible'
        assert ('make_reply', reply.id, s.reply.id) in calls

    def test_a_reply_is_rejected_when_the_post_has_comments_disabled(self, db_session):
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        s.post.comments_enabled = False
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'too late, comments are off', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(PostReplyValidationError, match='Comments are disabled'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_a_reply_containing_a_blocked_phrase_is_rejected(self, db_session):
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        from app.models import Site
        site = db.session.get(Site, 1)
        site.blocked_phrases = 'forbiddenword'
        db.session.commit()
        before = db.session.query(PostReply).count()
        payload = {'body': 'this has a forbiddenword in it', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        with pytest.raises(PostReplyValidationError, match='Blocked phrase'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == before

    def test_an_identical_resubmission_is_rejected_as_a_duplicate(self, db_session):
        s = _seed_for_reply()
        _clear_creation_guards(s.actor)
        before = db.session.query(PostReply).count()
        payload = {'body': 'say it once', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))
        after_first = db.session.query(PostReply).count()
        assert after_first == before + 1

        with pytest.raises(PostReplyValidationError, match='Duplicate reply'):
            make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))

        assert db.session.query(PostReply).count() == after_first

    def test_a_rate_limited_api_user_is_refused(self, db_session):
        """`extra_rate_limit_check` always returns False for now, so it is replaced to reach the refusal."""
        import app.shared.reply as reply_module
        s = _seed_for_reply()
        before = db.session.query(PostReply).count()
        payload = {'body': 'too fast', 'notify_author': False,
                   'language_id': None, 'distinguished': False}

        original = reply_module.extra_rate_limit_check
        reply_module.extra_rate_limit_check = lambda user: True
        try:
            with pytest.raises(Exception, match='rate_limited'):
                make_reply(payload, s.post, None, SRC_API, auth=bearer(s.actor))
        finally:
            reply_module.extra_rate_limit_check = original

        assert db.session.query(PostReply).count() == before
