"""The display preferences get_deduped_post_ids applies: what a member chose not to see (NSFW, NSFL, read posts, AI,
bots, other languages, low-quality communities), and what an anonymous visitor sees under CONTENT_WARNING.

For each preference one post trips the filter and is absent, and another differs in that one flag only and is present.
The second shows that the filter does not hide everything. `hide_nsfw` and `hide_nsfl` are on by default, so every test
of another preference turns both off.

The filters on other people's content are in tests/test_feed_visibility_filters.py.
"""
import pytest

import uuid

from app import db
from app.models import Language
from app.utils import get_deduped_post_ids
from tests.factories import feed_ids, make_community, make_instance, make_post, make_user, mark_post_read


def anon_feed_ids(app, community_ids, **kwargs):
    """The post ids get_deduped_post_ids returns for an anonymous viewer."""
    with app.test_request_context('/'):
        return get_deduped_post_ids(uuid.uuid4().hex, community_ids, 'new', **kwargs)


class TestHideNsfw:
    """hide_nsfw leaves out posts flagged NSFW."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_post_is_absent_when_hide_nsfw_is_set(self, app, db_session, redis_double):
        make_instance('nsfwhide.example')
        viewer = make_user(None, 'nsfwhideviewer', local=True)
        author = make_user(None, 'nsfwhideauthor', local=True)
        community = make_community('nsfwhidecomm')
        post = make_post(community, author, 'https://nsfwhide.example/posts/1')
        post.nsfw = True
        viewer.hide_nsfw = 1
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfw_post_is_present_when_hide_nsfw_is_set(self, app, db_session, redis_double):
        make_instance('nsfwokhome.example')
        viewer = make_user(None, 'nsfwokviewer', local=True)
        author = make_user(None, 'nsfwokauthor', local=True)
        community = make_community('nsfwokcomm')
        post = make_post(community, author, 'https://nsfwokhome.example/posts/1')
        viewer.hide_nsfw = 1
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestHideNsfl:
    """hide_nsfl leaves out posts flagged NSFL."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfl_post_is_absent_when_hide_nsfl_is_set(self, app, db_session, redis_double):
        make_instance('nsflhide.example')
        viewer = make_user(None, 'nsflhideviewer', local=True)
        author = make_user(None, 'nsflhideauthor', local=True)
        community = make_community('nsflhidecomm')
        post = make_post(community, author, 'https://nsflhide.example/posts/1')
        post.nsfl = True
        viewer.hide_nsfl = 1
        viewer.hide_nsfw = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_nsfl_post_is_present_when_hide_nsfl_is_set(self, app, db_session, redis_double):
        make_instance('nsflokhome.example')
        viewer = make_user(None, 'nsflokviewer', local=True)
        author = make_user(None, 'nsflokauthor', local=True)
        community = make_community('nsflokcomm')
        post = make_post(community, author, 'https://nsflokhome.example/posts/1')
        viewer.hide_nsfl = 1
        viewer.hide_nsfw = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestHideReadPosts:
    """hide_read_posts leaves out the posts the viewer has read."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_read_post_is_absent_when_hide_read_posts_is_set(self, app, db_session, redis_double):
        make_instance('readhide.example')
        viewer = make_user(None, 'readhideviewer', local=True)
        author = make_user(None, 'readhideauthor', local=True)
        community = make_community('readhidecomm')
        post = make_post(community, author, 'https://readhide.example/posts/1')
        viewer.hide_read_posts = True
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()
        mark_post_read(viewer, post)

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_unread_post_is_present_when_hide_read_posts_is_set(self, app, db_session, redis_double):
        make_instance('readokhome.example')
        viewer = make_user(None, 'readokviewer', local=True)
        author = make_user(None, 'readokauthor', local=True)
        community = make_community('readokcomm')
        post = make_post(community, author, 'https://readokhome.example/posts/1')
        viewer.hide_read_posts = True
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestHideGenAi:
    """hide_gen_ai set to 1 leaves out AI-generated posts. Its other values show or mark them, and 2 is the default."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_ai_generated_post_is_absent_when_hide_gen_ai_is_set(self, app, db_session, redis_double):
        make_instance('genaihide.example')
        viewer = make_user(None, 'genaihideviewer', local=True)
        author = make_user(None, 'genaihideauthor', local=True)
        community = make_community('genaihidecomm')
        post = make_post(community, author, 'https://genaihide.example/posts/1')
        post.ai_generated = True
        viewer.hide_gen_ai = 1
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_ai_generated_post_is_present_when_hide_gen_ai_is_set(self, app, db_session, redis_double):
        make_instance('genaiokhome.example')
        viewer = make_user(None, 'genaiokviewer', local=True)
        author = make_user(None, 'genaiokauthor', local=True)
        community = make_community('genaiokcomm')
        post = make_post(community, author, 'https://genaiokhome.example/posts/1')
        viewer.hide_gen_ai = 1
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestIgnoreBots:
    """ignore_bots leaves out posts made by a bot."""

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_bots_post_is_absent_when_ignore_bots_is_set(self, app, db_session, redis_double):
        make_instance('botshide.example')
        viewer = make_user(None, 'botshideviewer', local=True)
        author = make_user(None, 'botshideauthor', local=True)
        community = make_community('botshidecomm')
        post = make_post(community, author, 'https://botshide.example/posts/1')
        post.from_bot = True
        viewer.ignore_bots = 1
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_non_bots_post_is_present_when_ignore_bots_is_set(self, app, db_session, redis_double):
        make_instance('botsokhome.example')
        viewer = make_user(None, 'botsokviewer', local=True)
        author = make_user(None, 'botsokauthor', local=True)
        community = make_community('botsokcomm')
        post = make_post(community, author, 'https://botsokhome.example/posts/1')
        viewer.ignore_bots = 1
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestReadLanguageIds:
    """read_language_ids lists the languages the viewer reads. A post in another language is left out, but one without a
    language is always shown: unknown is not a language they did not choose.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_posts_unselected_language_is_absent(self, app, db_session, redis_double):
        make_instance('langhide.example')
        viewer = make_user(None, 'langhideviewer', local=True)
        author = make_user(None, 'langhideauthor', local=True)
        community = make_community('langhidecomm')
        post = make_post(community, author, 'https://langhide.example/posts/1')
        wanted = Language(code='en', name='English')
        other = Language(code='de', name='German')
        db.session.add_all([wanted, other])
        db.session.commit()
        post.language_id = other.id
        viewer.read_language_ids = [wanted.id]
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_posts_selected_language_is_present(self, app, db_session, redis_double):
        make_instance('langokhome.example')
        viewer = make_user(None, 'langokviewer', local=True)
        author = make_user(None, 'langokauthor', local=True)
        community = make_community('langokcomm')
        post = make_post(community, author, 'https://langokhome.example/posts/1')
        wanted = Language(code='en', name='English')
        db.session.add(wanted)
        db.session.commit()
        post.language_id = wanted.id
        viewer.read_language_ids = [wanted.id]
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_posts_null_language_is_present(self, app, db_session, redis_double):
        """The post's language stays unset, and NULL never matches an IN list, so it takes its own condition in the
        query.
        """
        make_instance('langnullhome.example')
        viewer = make_user(None, 'langnullviewer', local=True)
        author = make_user(None, 'langnullauthor', local=True)
        community = make_community('langnullcomm')
        post = make_post(community, author, 'https://langnullhome.example/posts/1')
        unrelated = Language(code='fr', name='French')
        db.session.add(unrelated)
        db.session.commit()
        viewer.read_language_ids = [unrelated.id]
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [community.id])

        assert post.id in ids


class TestHideLowQuality:
    """hide_low_quality leaves out the posts of communities flagged low quality. It reads the community's flag, not the
    post's, and applies only to the list of all communities, which is what [-1] asks for.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_low_quality_communitys_post_is_absent_when_hide_low_quality_is_set(
            self, app, db_session, redis_double):
        make_instance('lowqhide.example')
        viewer = make_user(None, 'lowqhideviewer', local=True)
        author = make_user(None, 'lowqhideauthor', local=True)
        community = make_community('lowqhidecomm')
        community.show_all = True
        community.low_quality = True
        db.session.commit()
        post = make_post(community, author, 'https://lowqhide.example/posts/1')
        viewer.hide_low_quality = True
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [-1])

        assert post.id not in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_normal_communitys_post_is_present_when_hide_low_quality_is_set(
            self, app, db_session, redis_double):
        make_instance('lowqokhome.example')
        viewer = make_user(None, 'lowqokviewer', local=True)
        author = make_user(None, 'lowqokauthor', local=True)
        community = make_community('lowqokcomm')
        community.show_all = True
        db.session.commit()
        post = make_post(community, author, 'https://lowqokhome.example/posts/1')
        viewer.hide_low_quality = True
        viewer.hide_nsfw = 0
        viewer.hide_nsfl = 0
        db.session.commit()

        ids = feed_ids(app, viewer, [-1])

        assert post.id in ids


class TestAnonymousContentWarningBranch:
    """An anonymous viewer has no preferences: CONTENT_WARNING decides whether NSFW posts are listed. The setting
    belongs to the whole process, so each test puts it back.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_post_is_present_to_anonymous_users_when_content_warning_is_configured(
            self, app, db_session, redis_double):
        make_instance('cwonhome.example')
        author = make_user(None, 'cwonauthor', local=True)
        community = make_community('cwoncomm')
        post = make_post(community, author, 'https://cwonhome.example/posts/1')
        post.nsfw = True
        db.session.commit()

        original = app.config['CONTENT_WARNING']
        app.config['CONTENT_WARNING'] = 1
        try:
            ids = anon_feed_ids(app, [community.id])
        finally:
            app.config['CONTENT_WARNING'] = original

        assert post.id in ids

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_post_is_absent_to_anonymous_users_when_content_warning_is_not_configured(
            self, app, db_session, redis_double):
        make_instance('cwoffhome.example')
        author = make_user(None, 'cwoffauthor', local=True)
        community = make_community('cwoffcomm')
        post = make_post(community, author, 'https://cwoffhome.example/posts/1')
        post.nsfw = True
        db.session.commit()

        original = app.config['CONTENT_WARNING']
        app.config['CONTENT_WARNING'] = 0
        try:
            ids = anon_feed_ids(app, [community.id])
        finally:
            app.config['CONTENT_WARNING'] = original

        assert post.id not in ids
