"""app/community/util.py: the post that announces a new community (`publicize_community`), and how a post's deletion is
sent to a worker.

The announcement is a link post in another server's community, built from the new community's title, link and
description, so a mistake would be published on somebody else's server.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.community.util import (delete_post_from_community, publicize_community,
                                publicize_community_task, save_icon_file)
from app.constants import POST_TYPE_LINK, SRC_WEB
from app.models import Community, Language, Site
from tests.factories import make_community, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    # a migration seeds the Language rows in production; the test database has none, and both language columns below
    # are foreign keys
    site_language = Language(code='und', name='Undetermined')
    poster_language = Language(code='en', name='English')
    db.session.add_all([site_language, poster_language])
    db.session.commit()
    site.language_id = site_language.id
    g.site = site
    db.session.commit()
    return SimpleNamespace(app=app, site=site, baseline=api_baseline)


def an_announcement_community(ap_id='newcommunities@lemmy.world'):
    community = make_community('newcommunities', host='lemmy.world')
    community.ap_id = ap_id
    db.session.commit()
    return community


class TestAnnouncingANewCommunity:

    @pytest.fixture
    def seeded(self, env):
        announcements = an_announcement_community()
        fresh = make_community('brandnew')
        fresh.title = 'Brand New Thing'
        fresh.description = 'a place for new things'
        db.session.commit()
        env.announcements = announcements
        env.fresh = fresh
        env.actor = make_user(env.baseline.instance_local, 'founder', local=True)
        env.poster_language = Language.query.filter_by(code='en').one()
        env.actor.language_id = env.poster_language.id
        db.session.commit()
        return env

    def _publicize(self, env):
        """What the announcement calls `make_post` with. It reads `current_user`, so the acting account is patched in.
        """
        calls = []
        with env.app.test_request_context('/'):
            with patch('app.community.util.current_user', env.actor), \
                    patch('app.shared.post.make_post',
                          side_effect=lambda *args, **kwargs: calls.append((args, kwargs))):
                publicize_community(env.fresh)
        return calls

    def test_the_post_goes_to_the_announcement_community(self, seeded):
        """Inside the function `community` first names the new community and then the one that announces it. The post
        must land in the second.
        """
        calls = self._publicize(seeded)

        assert len(calls) == 1
        args, kwargs = calls[0]
        form, target, post_type, source = args
        assert target.id == seeded.announcements.id
        assert post_type == POST_TYPE_LINK
        assert source == SRC_WEB

    def test_the_post_carries_the_new_communitys_title_link_and_description(self, seeded):
        """The body starts with the `!name@host` form, which other software resolves."""
        form = self._publicize(seeded)[0][0][0]

        assert form.title.data == 'Brand New Thing'
        assert form.link_url.data == seeded.fresh.public_url()
        assert seeded.fresh.lemmy_link() in form.body.data
        assert 'a place for new things' in form.body.data

    def test_a_community_with_no_description_still_posts(self, seeded):
        """The description is optional, and None cannot be joined to the body."""
        seeded.fresh.description = None
        db.session.commit()

        form = self._publicize(seeded)[0][0][0]

        assert form.body.data.strip() == seeded.fresh.lemmy_link()

    def test_the_language_comes_from_the_poster_and_falls_back_to_the_site(self, seeded):
        """A poster who never chose a language posts in the site's."""
        with_preference = self._publicize(seeded)[0][0][0]

        seeded.actor.language_id = None
        db.session.commit()
        without = self._publicize(seeded)[0][0][0]

        assert with_preference.language_id.data == seeded.poster_language.id
        assert without.language_id.data == seeded.site.language_id

    def test_nothing_is_posted_when_the_announcement_community_is_unknown(self, env):
        """An instance that has never met the announcement community has no row for it."""
        fresh = make_community('brandnew')
        db.session.commit()
        env.fresh = fresh
        env.actor = make_user(env.baseline.instance_local, 'founder', local=True)
        db.session.commit()

        assert self._publicize(env) == []

    def test_a_debug_instance_announces_somewhere_else(self, seeded, monkeypatch):
        """A developer's test communities must not be announced to the public."""
        playground = make_community('playground', host='piefed.social')
        playground.ap_id = 'playground@piefed.social'
        db.session.commit()
        monkeypatch.setattr(seeded.app, 'debug', True)

        calls = self._publicize(seeded)

        assert calls[0][0][1].id == playground.id


class TestTheCommunityPublicityTask:
    """`publicize_community_task` asks eight Lemmy instances to resolve the new community, so that it turns up in their
    searches. Its call is disabled today (`publicize_community` says why), but the task is live code.
    """

    def test_it_asks_every_instance_to_resolve_the_community(self, env):
        community = make_community('brandnew')
        db.session.commit()
        calls = []

        with patch('app.community.util.get_request',
                   side_effect=lambda url, *a, **k: calls.append(url)):
            publicize_community_task(community.id)

        assert len(calls) == 8
        assert all(community.lemmy_link() in url for url in calls)
        assert all('/api/v3/resolve_object?q=' in url for url in calls)
        # eight different instances, not one asked eight times
        assert len({url.split('/api/')[0] for url in calls}) == 8

    def test_a_community_that_has_been_deleted_asks_nobody(self, env):
        """The task gets an id and runs later, so the community may be gone by then."""
        calls = []

        with patch('app.community.util.get_request',
                   side_effect=lambda url, *a, **k: calls.append(url)):
            publicize_community_task(999999)

        assert calls == []


class TestDeletingAPostFromACommunity:
    """In debug the task runs inline, so a developer sees its traceback. In production it is queued."""

    def test_in_production_the_work_is_queued(self, env, monkeypatch):
        actor = make_user(env.baseline.instance_local, 'remover', local=True)
        db.session.commit()
        monkeypatch.setattr(env.app, 'debug', False)
        queued = []

        with env.app.test_request_context('/'):
            with patch('app.community.util.current_user', actor), \
                    patch('app.community.util.delete_post_from_community_task') as task:
                task.delay.side_effect = lambda *args: queued.append(args)
                delete_post_from_community(7)

        assert queued == [(7, actor.id)]

    def test_in_debug_it_runs_inline(self, env, monkeypatch):
        actor = make_user(env.baseline.instance_local, 'remover', local=True)
        db.session.commit()
        monkeypatch.setattr(env.app, 'debug', True)
        ran = []

        with env.app.test_request_context('/'):
            with patch('app.community.util.current_user', actor), \
                    patch('app.community.util.delete_post_from_community_task') as task:
                task.side_effect = lambda *args: ran.append(args)
                delete_post_from_community(7)

                assert task.delay.call_count == 0

        assert ran == [(7, actor.id)]


class TestAnIconUploadThisSiteWillNotAccept:

    def test_a_disallowed_extension_is_refused_before_anything_is_written(self, env):
        """The refusal comes before `save()`, so a rejected file never reaches the disk."""
        from werkzeug.exceptions import BadRequest

        saved = []
        upload = SimpleNamespace(filename='payload.exe',
                                 save=lambda path: saved.append(path))

        with env.app.test_request_context('/'):
            with pytest.raises(BadRequest):
                save_icon_file(upload)

        assert saved == []
