"""`app.utils.apply_feed_url_rules`, the validator for a feed's url in both feed forms. After refusing a '-' it rewrites
`self.url.data`, and validates the result, so the tests check the rewritten url as well as the result.

The two forms take different branches. AddCopyFeedForm has no `feed_id`; EditFeedForm has one, 0 until the route sets
it, and leaves that feed out of the search for a name already taken. The validator is called directly, without the
forms' other validators.
"""
import re

import pytest
from flask_login import login_user
from wtforms.validators import ValidationError

from app import db
from app.admin.forms import AddUserForm
from app.auth.forms import RegistrationForm
from app.feed.forms import AddCopyFeedForm, EditFeedForm
from app.models import Feed
from app.utils import apply_feed_url_rules
from tests.factories import make_instance, make_user


def local_user(name):
    """A local account. The instance is made first, because make_user points at instance 1."""
    instance = make_instance(f'{name}.example')
    return make_user(instance, name, local=True)


def make_feed(owner, name, public=True):
    """A feed of `owner`'s."""
    feed = Feed(user_id=owner.id, title=name, name=name, public=public, instance_id=1)
    db.session.add(feed)
    db.session.commit()
    return feed


def create_form(app, viewer, url, public):
    """Validate with AddCopyFeedForm, which has no `feed_id`. Returns the result, the rewritten url and the errors."""
    with app.test_request_context('/'):
        login_user(viewer)
        form = AddCopyFeedForm(meta={'csrf': False})
        form.url.data = url
        form.public.data = public
        # A field's `errors` is a tuple until its own validate() has run, which it always has in production.
        form.url.errors = []
        result = apply_feed_url_rules(form)
        return result, form.url.data, list(form.url.errors)


def edit_form(app, viewer, url, public, feed_id=None):
    """Validate with EditFeedForm. `feed_id=None` leaves the class's 0."""
    with app.test_request_context('/'):
        login_user(viewer)
        form = EditFeedForm(meta={'csrf': False})
        if feed_id is not None:
            form.feed_id = feed_id
        form.url.data = url
        form.public.data = public
        form.url.errors = []
        result = apply_feed_url_rules(form)
        return result, form.url.data, list(form.url.errors)


class TestDashIsRejected:
    """A '-' is refused before the url is rewritten."""

    def test_a_dash_in_the_url_is_rejected(self, app, db_session):
        viewer = local_user('dashviewer')
        result, url_data, errors = create_form(app, viewer, 'my-feed', True)

        assert result is False
        assert len(errors) == 1
        # Not rewritten: this check comes first.
        assert url_data == 'my-feed'
        # The pattern refuses a '-' too, so only the message shows which check refused it.
        assert str(errors[0]) == '- cannot be in Url. Use _ instead?'

    def test_a_url_with_no_dash_is_not_rejected_by_this_rule(self, app, db_session):
        viewer = local_user('nodashviewer')
        result, url_data, errors = create_form(app, viewer, 'myfeed', True)

        assert result is True
        assert errors == []
        assert url_data == 'myfeed'


class TestPrivateNoSlashAppendsUsername:
    """A private feed's url ends in its owner's name."""

    def test_private_url_with_no_slash_gets_the_username_appended(self, app, db_session):
        viewer = local_user('privateappend')
        result, url_data, errors = create_form(app, viewer, 'MyFeed', False)

        assert url_data == 'myfeed/privateappend'
        assert result is True
        assert errors == []


class TestPublicWithSlashStripsToFirstSegment:
    """A public feed's url has one part."""

    def test_public_url_with_a_slash_is_truncated_to_the_first_segment(self, app, db_session):
        viewer = local_user('publicslash')
        result, url_data, errors = create_form(app, viewer, 'myfeed/extra', True)

        assert url_data == 'myfeed'
        assert result is True
        assert errors == []


class TestNeitherRuleStripsAndLowers:
    """The other urls are only stripped and lowercased."""

    def test_public_url_with_no_slash_is_only_stripped_and_lowered(self, app, db_session):
        viewer = local_user('elseviewer')
        result, url_data, errors = create_form(app, viewer, '  MyFeed  ', True)

        assert url_data == 'myfeed'
        assert result is True
        assert errors == []

    def test_private_url_that_already_has_a_slash_is_left_alone(self, app, db_session):
        """It already has its second part."""
        viewer = local_user('elseviewer2')
        result, url_data, errors = create_form(app, viewer, 'myfeed/elseviewer2', False)

        assert url_data == 'myfeed/elseviewer2'
        assert result is True
        assert errors == []


class TestRegexRejectsNonAlphanumeric:
    """The pattern is checked on the rewritten url. A private one may end in '/<username>'."""

    def test_public_regex_rejects_a_non_alphanumeric_character(self, app, db_session):
        viewer = local_user('regexpublic')
        # '!' is a character the rewriting leaves in place.
        result, url_data, errors = create_form(app, viewer, 'my!feed', True)

        assert result is False
        assert len(errors) == 1
        assert url_data == 'my!feed'
        # The check for a '-' also gives one error, so only the message shows which check refused it.
        assert str(errors[0]) == 'Feed urls can only contain letters, numbers, and underscores.'

    def test_private_regex_rejects_a_non_alphanumeric_character(self, app, db_session):
        viewer = local_user('regexprivate')
        result, url_data, errors = create_form(app, viewer, 'my!feed', False)

        assert result is False
        assert len(errors) == 1
        # The username was added before the pattern was checked.
        assert url_data == 'my!feed/regexprivate'


class TestUniquenessNoFeedId:
    """With no `feed_id` no feed is left out of the search for the name."""

    def test_an_existing_name_is_rejected(self, app, db_session):
        viewer = local_user('uniqnofeedid')
        make_feed(viewer, 'takenname', public=True)

        result, url_data, errors = create_form(app, viewer, 'TakenName', True)

        assert result is False
        assert len(errors) == 1
        assert url_data == 'takenname'

    def test_an_unused_name_is_accepted(self, app, db_session):
        viewer = local_user('uniqnofeedidfree')

        result, url_data, errors = create_form(app, viewer, 'freshname', True)

        assert result is True
        assert errors == []
        assert url_data == 'freshname'


class TestUniquenessWithFeedId:
    """With a `feed_id` that feed is left out of the search."""

    def test_same_name_different_feed_id_is_rejected(self, app, db_session):
        viewer = local_user('uniqdifferentid')
        existing = make_feed(viewer, 'sharedname', public=True)

        result, url_data, errors = edit_form(app, viewer, 'SharedName', True, feed_id=existing.id + 1)

        assert result is False
        assert len(errors) == 1
        assert url_data == 'sharedname'

    def test_same_name_same_feed_id_is_accepted(self, app, db_session):
        """A feed may keep its own name."""
        viewer = local_user('uniqsameid')
        existing = make_feed(viewer, 'ownname', public=True)

        result, url_data, errors = edit_form(app, viewer, 'OwnName', True, feed_id=existing.id)

        assert result is True
        assert errors == []
        assert url_data == 'ownname'


class TestEditFormDefaultFeedIdZero:
    """No feed has id 0, so the default leaves nothing out."""

    def test_default_feed_id_zero_still_rejects_a_real_collision(self, app, db_session):
        viewer = local_user('defaultfeedid')
        make_feed(viewer, 'zeroidname', public=True)
        assert Feed.query.filter(Feed.name == 'zeroidname').first().id != 0

        result, url_data, errors = edit_form(app, viewer, 'ZeroIdName', True, feed_id=None)

        assert result is False
        assert len(errors) == 1
        assert url_data == 'zeroidname'


class TestUsernameRegexMetacharacterProbe:
    """The private pattern holds the account's name, which must be escaped. Neither form lets a new account have such a
    name, but a database may hold an older one. More cases are in tests/test_username_regex_metacharacters.py.
    """

    def test_username_regex_metacharacters_are_escaped(self, app, db_session):
        viewer = local_user('a.b')

        # Proves the case: unescaped, the '.' would match the 'X' of another account's name.
        assert re.match(r'^[a-zA-Z0-9_]+(?:/' + viewer.user_name.lower() + ')?$', 'myfeed/aXb')
        assert viewer.user_name != 'aXb'

        # It already has a '/', so no username is added to it.
        result, url_data, errors = create_form(app, viewer, 'myfeed/aXb', False)

        assert result is False
        assert len(errors) == 1
        assert str(errors[0]) == 'Feed urls can only contain letters, numbers, and underscores.'
        assert url_data == 'myfeed/axb'

    def test_both_user_creation_paths_enforce_the_charset(self, app, db_session):
        """Both the registration form and the admin's form refuse it."""
        with app.test_request_context('/'):
            for form in (RegistrationForm(meta={'csrf': False}), AddUserForm(meta={'csrf': False})):
                form.user_name.data = 'a.b'
                with pytest.raises(ValidationError) as caught:
                    form.validate_user_name(form.user_name)
                assert str(caught.value) == 'User names can only contain letters, numbers, and underscores.'
