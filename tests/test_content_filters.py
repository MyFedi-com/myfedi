"""A user's keyword filters, on a post's title and on a reply's body.

`blocked_by_content_filter` is written twice, on Post and on PostReply. Both answer the name of the filter that
matched, so the page can say which one hid the content, or False. The two must agree: one filter, one meaning.
"""
import pytest
from flask import g

from app import db
from app.models import Post, PostReply, Site


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    db.session.commit()
    post = db.session.get(Post, api_baseline.post1.id)
    reply = db.session.get(PostReply, api_baseline.reply1.id)
    return SimpleNamespace(baseline=api_baseline, post=post, reply=reply,
                           # a viewer who is NOT the author of either
                           viewer=api_baseline.user1.id)


SPOILERS = {'spoilers': ['ass']}


SOMEBODY_ELSE = object()   # env.viewer; None is a viewer too, the anonymous one


def post_says(env, title, filters=SPOILERS, viewer=SOMEBODY_ELSE):
    env.post.title = title
    db.session.commit()
    return env.post.blocked_by_content_filter(
        filters, env.viewer if viewer is SOMEBODY_ELSE else viewer)


def reply_says(env, body, filters=SPOILERS, viewer=SOMEBODY_ELSE):
    env.reply.body = body
    db.session.commit()
    return env.reply.blocked_by_content_filter(
        filters, env.viewer if viewer is SOMEBODY_ELSE else viewer)


class TestWhatAFilterMatches:
    @pytest.mark.parametrize('content', ['ass', 'an ass', 'ASS', 'Ass here',
                                         'one ass two'])
    def test_a_whole_word_is_filtered(self, env, content):
        assert post_says(env, content) == 'spoilers'
        assert reply_says(env, content) == 'spoilers'

    @pytest.mark.parametrize('content', ['a classic passage', 'classic', 'passage',
                                         'assorted', 'brass'])
    def test_a_substring_is_not(self, env, content):
        """A filter on "ass" must not hide every text with "class" or "passage" in it."""
        assert post_says(env, content) is False
        assert reply_says(env, content) is False

    @pytest.mark.parametrize('content', ['the red wedding scene', 'RED WEDDING!', 'red wedding'])
    def test_a_phrase_keyword_matches_the_whole_phrase(self, env, content):
        """A keyword may be several words. It matches as a whole phrase only."""
        filters = {'spoilers': ['Red Wedding']}

        assert post_says(env, content, filters) == 'spoilers'
        assert reply_says(env, content, filters) == 'spoilers'

    @pytest.mark.parametrize('content', ['red weddings', 'shred wedding', 'red\nwedding', 'wedding red'])
    def test_a_phrase_keyword_is_not_part_of_other_words(self, env, content):
        filters = {'spoilers': ['red wedding']}

        assert post_says(env, content, filters) is False
        assert reply_says(env, content, filters) is False

    def test_a_keyword_with_regex_characters_is_taken_literally(self, env):
        filters = {'spoilers': ['c++', 'a.b']}

        assert post_says(env, 'learning c++ today', filters) == 'spoilers'
        assert post_says(env, 'aXb', filters) is False

    def test_punctuation_does_not_hide_a_match(self, env):
        assert post_says(env, 'what an (ass).') == 'spoilers'
        assert reply_says(env, 'what an (ass).') == 'spoilers'

    def test_an_uppercase_keyword_still_matches(self, env):
        filters = {'spoilers': ['Ass']}

        assert post_says(env, 'ass', filters) == 'spoilers'
        assert reply_says(env, 'ass', filters) == 'spoilers'

    def test_the_name_of_the_matching_filter_comes_back(self, env):
        """The template shows which filter hid the content."""
        filters = {'sport': ['football'], 'spoilers': ['ending']}

        assert post_says(env, 'the ending', filters) == 'spoilers'
        assert reply_says(env, 'the football', filters) == 'sport'

    @pytest.mark.parametrize('first, second', [('a', 'b'), ('b', 'a')])
    def test_the_first_matching_filter_wins(self, env, first, second):
        filters = {'no match': ['other'], first: ['word'], second: ['word']}

        assert post_says(env, 'word', filters) == first
        assert reply_says(env, 'word', filters) == first

    @pytest.mark.parametrize('filters', [None, {}, {'empty': []}])
    def test_no_filters_means_nothing_is_hidden(self, env, filters):
        assert post_says(env, 'ass', filters) is False
        assert reply_says(env, 'ass', filters) is False


class TestYourOwnContent:
    def test_your_own_post_is_never_hidden(self, env):
        assert post_says(env, 'ass', viewer=env.post.user_id) is False

    def test_your_own_reply_is_never_hidden(self, env):
        assert reply_says(env, 'ass', viewer=env.reply.user_id) is False

    def test_somebody_elses_still_is(self, env):
        assert post_says(env, 'ass', viewer=env.viewer) == 'spoilers'
        assert reply_says(env, 'ass', viewer=env.viewer) == 'spoilers'

    def test_an_anonymous_viewer_sees_the_filter_applied(self, env):
        assert post_says(env, 'ass', viewer=None) == 'spoilers'
        assert reply_says(env, 'ass', viewer=None) == 'spoilers'


class TestAReplyWithNoBody:
    """`PostReply.body` is nullable, and a peer that sends a null `source.content` leaves it so. One such reply must
    not crash the page of everybody who filters.
    """

    def test_a_null_body_is_not_filtered(self, env):
        assert reply_says(env, None) is False

    def test_a_null_body_with_no_filters(self, env):
        assert reply_says(env, None, None) is False

    def test_an_empty_body(self, env):
        assert reply_says(env, '') is False


class TestThePostSideHasNoNullToWorryAbout:
    def test_an_empty_title(self, env):
        assert post_says(env, '') is False


class TestTheTwoAgree:
    """The same content and filters get the same answer from a post and from a reply."""

    CONTENT = ['ass', 'ASS', 'a classic passage', 'assorted', 'what an (ass).',
               'nothing here', '', 'ass ass ass', 'Ass']
    FILTERS = [SPOILERS, {'spoilers': ['Ass']}, {'x': ['ass', 'other']},
               {'a': ['nothing']}, None, {}]

    @pytest.mark.parametrize('content', CONTENT)
    @pytest.mark.parametrize('filters', FILTERS)
    def test_the_same_verdict_for_the_same_words(self, env, content, filters):
        assert post_says(env, content, filters) == reply_says(env, content, filters)


class TestLanguageVariants:
    """A viewer may be shown another language version of the content, so a keyword in any version filters it."""

    def test_a_keyword_only_in_a_variant_title_filters_the_post(self, env):
        env.post.language_variants = {'fr': {'title': 'un ass', 'body_html': '<p>x</p>', 'cw': None}}
        assert post_says(env, 'harmless') == 'spoilers'

    def test_a_variant_without_a_title_does_not_break_the_post_filter(self, env):
        env.post.language_variants = {'fr': {'title': None, 'body_html': '<p>x</p>', 'cw': None}}
        assert post_says(env, 'harmless') is False

    def test_a_keyword_only_in_a_variant_body_filters_the_reply(self, env):
        env.reply.language_variants = {'fr': {'title': None, 'body_html': '<p>un <b>ass</b></p>', 'cw': None}}
        assert reply_says(env, 'harmless') == 'spoilers'

    def test_clean_variants_leave_both_unfiltered(self, env):
        env.post.language_variants = {'fr': {'title': 'bonjour', 'body_html': '<p>x</p>', 'cw': None}}
        env.reply.language_variants = {'fr': {'title': None, 'body_html': '<p>salut</p>', 'cw': None}}
        assert post_says(env, 'harmless') is False and reply_says(env, 'harmless') is False
