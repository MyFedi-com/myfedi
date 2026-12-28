"""The admin's two lists of blocked words, one for actor names and one for bios: `actor_contains_blocked_words` and
`actor_profile_contains_blocked_words` in app/utils.py.

An empty entry must be skipped, because an empty string is in every name. A textarea easily adds one, and every remote
actor and every name typed at sign-up would then be blocked.
"""
import pytest

from app import db
from app.models import Site
from app.utils import (actor_contains_blocked_words,
                       actor_profile_contains_blocked_words, set_setting)
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

# One word, plus whatever a textarea adds.
EMPTY_ENTRY_SETTINGS = ['spam\n', 'spam\r\n', '\nspam', 'spam\n\nscam',
                        '  \n spam', 'spam\n   \n', '\n\nspam\n\n']


@pytest.fixture
def actor(app, db_session):
    """A remote user with an ordinary name and bio."""
    instance = make_instance('peer.blocked.test')
    user = make_user(instance, 'innocent')
    user.about_html = '<p>a perfectly ordinary bio</p>'
    db.session.commit()
    return user


def block(names=None, bios=None):
    if names is not None:
        set_setting('actor_blocked_words', names)
    if bios is not None:
        set_setting('actor_bio_blocked_words', bios)


class TestAnEmptyEntryInTheNameList:
    """A blank line in the name list blocks nobody by itself."""
    @pytest.mark.parametrize('setting', EMPTY_ENTRY_SETTINGS)
    def test_an_innocent_actor_is_not_blocked(self, app, actor, setting):
        block(names=setting)

        assert actor_contains_blocked_words('innocent@peer.blocked.test') is False

    @pytest.mark.parametrize('setting', EMPTY_ENTRY_SETTINGS)
    def test_the_real_entries_still_block(self, app, actor, setting):
        """`spam` is in every setting above and must still match."""
        block(names=setting)

        assert actor_contains_blocked_words('spammer@peer.blocked.test') is True

    def test_a_list_of_only_blank_lines_blocks_nobody(self, app, actor):
        block(names='\n\n   \n')

        assert actor_contains_blocked_words('anyone@peer.blocked.test') is False


class TestAnEmptyEntryInTheBioList:
    """A blank line in the bio list blocks nobody by itself."""
    @pytest.mark.parametrize('setting', EMPTY_ENTRY_SETTINGS)
    def test_an_ordinary_bio_is_not_blocked(self, app, actor, setting):
        block(bios=setting)

        assert actor_profile_contains_blocked_words(actor) is False

    @pytest.mark.parametrize('setting', EMPTY_ENTRY_SETTINGS)
    def test_a_matching_bio_still_blocks(self, app, actor, setting):
        block(bios=setting)
        actor.about_html = '<p>buy cheap SPAM here</p>'
        db.session.commit()

        assert actor_profile_contains_blocked_words(actor) is True


class TestTheNameCheck:
    """How the name list matches when it holds only real entries."""
    def test_no_setting_blocks_nobody(self, app, actor):
        assert actor_contains_blocked_words('anyone@peer.blocked.test') is False

    def test_it_is_a_substring_match(self, app, actor):
        """`spam` blocks `notspammer` too."""
        block(names='spam')

        assert actor_contains_blocked_words('notspammer@peer.blocked.test') is True

    def test_it_ignores_case_on_both_sides(self, app, actor):
        block(names='SPAM')

        assert actor_contains_blocked_words('Spammer@Peer.Blocked.Test') is True

    def test_padding_around_an_entry_is_ignored(self, app, actor):
        block(names='   spam   ')

        assert actor_contains_blocked_words('spammer@peer.blocked.test') is True

    def test_several_entries_are_all_checked(self, app, actor):
        block(names='spam\nscam\nphish')

        assert actor_contains_blocked_words('phisher@peer.blocked.test') is True

    def test_a_word_that_does_not_appear_does_not_block(self, app, actor):
        block(names='spam\nscam')

        assert actor_contains_blocked_words('honest@peer.blocked.test') is False


class TestTheBioCheck:
    """How the bio list matches, and which actors it does not look at."""
    def test_no_setting_blocks_nobody(self, app, actor):
        assert actor_profile_contains_blocked_words(actor) is False

    def test_a_user_with_no_bio_is_not_blocked(self, app, actor):
        """`about_html` is None for an actor who has written nothing."""
        block(bios='spam')
        actor.about_html = None
        db.session.commit()

        assert actor_profile_contains_blocked_words(actor) is False

    @pytest.mark.parametrize('value', [None, 'a string', 5, []])
    def test_anything_that_is_not_a_user_is_not_blocked(self, app, value):
        """The function takes whatever the caller found, which may not be a user."""
        assert actor_profile_contains_blocked_words(value) is False

    def test_a_community_is_not_blocked_by_the_bio_list(self, app, actor):
        """A community has an `about_html` too, but this list is only for users."""
        from tests.factories import make_community

        block(bios='spam')
        community = make_community('somecommunity')
        db.session.commit()

        assert actor_profile_contains_blocked_words(community) is False

    def test_it_ignores_case(self, app, actor):
        block(bios='SPAM')
        actor.about_html = '<p>buy cheap spam</p>'
        db.session.commit()

        assert actor_profile_contains_blocked_words(actor) is True

    def test_a_word_split_by_a_tag_is_not_matched(self, app, actor):
        """The check runs over the raw HTML, so a word split by a tag is not found. This records what happens now, not
        what would be best.
        """
        block(bios='spam')
        actor.about_html = '<p>sp<em>am</em></p>'
        db.session.commit()

        assert actor_profile_contains_blocked_words(actor) is False
