"""Validators of a whole value must use `fullmatch`: in Python `$` also matches just before one trailing newline, so
`match` with an anchored pattern lets such a value through.

Three validators are tested. `hash_matches_blocked_image` puts its argument in SQL, where a newline makes Postgres
raise and abort the transaction. The user name rule guards a column and every actor url built from it. The community
url rule is the third. A scan of app/ then checks that no `$` pattern is used with `match`, where the pattern is in the
call or compiled in the same file."""
import re

import pytest
from flask import g
from flask_login import login_user

from app import db
from app.models import Site, User
from app.utils import BINARY_RE, hash_matches_blocked_image
from app.user_names import USER_NAME_CHARSET_RE

pytestmark = pytest.mark.usefixtures('site')

A_HASH = '0' * 256


class TestWhatTheAnchorAccepts:
    """Which values the two compiled patterns accept."""

    @pytest.mark.parametrize('pattern', [BINARY_RE, USER_NAME_CHARSET_RE,
                                         re.compile(r'^[a-zA-Z0-9_]+$')])
    def test_match_and_fullmatch_differ_only_for_a_trailing_newline(self, pattern):
        """The premise: the two methods disagree only about a value ending in exactly one newline."""
        body = '0101' if pattern is BINARY_RE else 'alice'

        assert bool(pattern.match(body)) is True
        assert bool(pattern.fullmatch(body)) is True
        assert bool(pattern.match(body + '\n')) != bool(pattern.fullmatch(body + '\n'))
        assert bool(pattern.match(body + '\n\n')) is False

    @pytest.mark.parametrize('suffix', ['\n', '\r\n'])
    def test_the_binary_guard_now_refuses_a_trailing_newline(self, suffix):
        assert BINARY_RE.fullmatch(A_HASH + suffix) is None

    @pytest.mark.parametrize('value', ['alice\n', 'alice\r\n', 'alice\r'])
    def test_the_user_name_guard_now_refuses_one_too(self, value):
        assert USER_NAME_CHARSET_RE.fullmatch(value) is None

    def test_a_clean_value_is_still_accepted(self, value=None):
        assert BINARY_RE.fullmatch(A_HASH) is not None
        assert USER_NAME_CHARSET_RE.fullmatch('alice_99') is not None


class TestTheBlockedImageHash:
    """hash_matches_blocked_image refuses anything that is not a binary string before it reaches SQL."""

    def test_a_clean_hash_is_answered_not_raised(self, app, db_session):
        assert hash_matches_blocked_image(A_HASH) is False

    @pytest.mark.parametrize('bad', [A_HASH + '\n', A_HASH + '\r\n', '\n' + A_HASH,
                                     A_HASH + ' ', A_HASH + 'x', '', 'not binary',
                                     A_HASH + "'; DROP TABLE post; --"])
    def test_anything_that_is_not_binary_is_refused_without_touching_postgres(
            self, app, db_session, bad):
        assert hash_matches_blocked_image(bad) is False

    def test_the_session_is_still_usable_afterwards(self, app, db_session):
        """A bad value that reached Postgres would abort the transaction and take the rest of the request with it."""
        assert hash_matches_blocked_image(A_HASH + '\n') is False

        assert db.session.get(Site, 1) is not None

    def test_a_hash_matching_a_blocked_image_answers_true(self, app, db_session):
        """Every other test here expects False, which a guard that refuses everything would also give. The column is
        BIT(256), hence the cast."""
        from sqlalchemy import text
        from app.models import BlockedImage

        db.session.execute(
            text("INSERT INTO blocked_image (file_name, note, hash) "
                 "VALUES ('x.png', 'n', CAST(:h AS BIT(256)))"), {'h': A_HASH})
        db.session.commit()
        assert BlockedImage.query.count() == 1

        assert hash_matches_blocked_image(A_HASH) is True

    def test_a_hash_far_from_every_blocked_image_answers_false(self, app,
                                                               db_session):
        """256 differing bits is far past the 15 at which images stop counting as the same."""
        from sqlalchemy import text

        db.session.execute(
            text("INSERT INTO blocked_image (file_name, note, hash) "
                 "VALUES ('x.png', 'n', CAST(:h AS BIT(256)))"), {'h': A_HASH})
        db.session.commit()

        assert hash_matches_blocked_image('1' * 256) is False

    def test_a_hash_of_the_wrong_length_is_still_answered(self, app, db_session):
        """The guard checks the characters only, so a short binary string still goes to Postgres."""
        assert hash_matches_blocked_image('0101') is False


class TestWhatRetrieveImageHashReturns:
    """retrieve_image_hash trims what the hashing service sends."""

    def _fetch(self, app, monkeypatch, payload, quality=90):
        from unittest.mock import MagicMock
        from app import utils

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {'quality': quality, **payload}
        monkeypatch.setattr(utils, 'get_request', lambda *a, **k: response)
        monkeypatch.setitem(app.config, 'IMAGE_HASHING_ENDPOINT',
                            'https://hashing.test/')
        return utils.retrieve_image_hash('https://example.test/i.png')

    def test_a_hash_with_a_trailing_newline_is_stripped(self, app, db_session,
                                                        monkeypatch):
        """Without the strip, a service that ends its hashes with a newline would have every one refused by the guard,
        and the blocklist would silently stop matching."""
        assert self._fetch(app, monkeypatch,
                           {'pdq_hash_binary': A_HASH + '\n'}) == A_HASH

    def test_surrounding_whitespace_goes_too(self, app, db_session, monkeypatch):
        assert self._fetch(app, monkeypatch,
                           {'pdq_hash_binary': f'  {A_HASH}\r\n'}) == A_HASH

    def test_a_clean_hash_is_unchanged(self, app, db_session, monkeypatch):
        assert self._fetch(app, monkeypatch, {'pdq_hash_binary': A_HASH}) == A_HASH

    def test_a_hash_that_is_not_a_string_is_still_refused(self, app, db_session,
                                                          monkeypatch):
        assert self._fetch(app, monkeypatch, {'pdq_hash_binary': 1010}) is None

    def test_a_stripped_hash_is_then_accepted_by_the_guard(self, app, db_session,
                                                           monkeypatch):
        hash_value = self._fetch(app, monkeypatch,
                                 {'pdq_hash_binary': A_HASH + '\n'})

        assert BINARY_RE.fullmatch(hash_value) is not None
        assert hash_matches_blocked_image(hash_value) is False


class TestTheUserNameCharset:
    """The user name rule shared by self-registration and the admin's add-user form."""

    def _validated(self, app, form_cls, value):
        """Run the form's own `validate_user_name` on `value`; returns whether it passed, and the value left on the
        field or the refusal."""
        from wtforms import ValidationError

        class _Field:
            def __init__(self, data):
                self.data = data

        field = _Field(value)
        form = form_cls.__new__(form_cls)
        form.site_domain = _Field(None)  # checked on the domain the form's picker names; none: the default
        try:
            form_cls.validate_user_name(form, field)
            return True, field.data
        except ValidationError as refusal:
            return False, str(refusal)

    def test_the_shared_helper_refuses_a_trailing_newline(self, app, db_session):
        from wtforms import ValidationError
        from app.user_names import validate_user_name_charset

        class _Field:
            data = 'alice\n'

        with pytest.raises(ValidationError):
            validate_user_name_charset(_Field())

    def test_the_shared_helper_accepts_an_ordinary_name(self, app, db_session):
        from app.user_names import validate_user_name_charset

        class _Field:
            data = 'alice_99'

        assert validate_user_name_charset(_Field()) is None

    def test_the_admin_form_strips_before_it_validates(self, app, db_session):
        """The route stores the field's data as it is, so what this hook leaves there is what reaches the column."""
        from app.admin.forms import AddUserForm

        accepted, data = self._validated(app, AddUserForm, '  alice  ')

        assert accepted is True
        assert data == 'alice'

    def test_the_admin_form_still_refuses_a_name_with_a_newline_inside_it(
            self, app, db_session):
        """Stripping handles the ends only."""
        from app.admin.forms import AddUserForm

        accepted, _ = self._validated(app, AddUserForm, 'al\nice')

        assert accepted is False


def test_no_anchored_pattern_in_app_is_checked_with_match():
    """Reads the source of app/ as an AST, so that a compiled pattern is found through the name it was given. `match`
    with an unanchored pattern is a prefix test and is fine."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / 'app'
    offenders = []
    for path in sorted(root.glob('**/*.py')):
        tree = ast.parse(path.read_text())
        patterns = {}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == 'compile'
                    and node.value.args
                    and isinstance(node.value.args[0], ast.Constant)):
                patterns[node.targets[0].id] = node.value.args[0].value
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'match'):
                continue
            base = ast.unparse(node.func.value)
            literal = None
            if base == 're' and node.args and isinstance(node.args[0], ast.Constant):
                literal = node.args[0].value
            pattern = patterns.get(base, literal)
            if isinstance(pattern, str) and pattern.endswith('$'):
                offenders.append(f'{path.name}:{node.lineno} {base} {pattern!r}')

    assert offenders == []


class TestTheCommunityUrlCharset:
    """AddCommunityForm refuses a url outside `[a-zA-Z0-9_]`. It slugifies what it accepts a few lines later, but that
    does not make the check redundant: the user should be told, not given another name."""

    def _validated(self, app, url):
        """Validate the form with `url` and everything else in order. The route fills in the select choices, so they are
        given here."""
        from werkzeug.datastructures import MultiDict

        from app.community.forms import AddCommunityForm

        # Bound as form data: validate() starts with the fields' own validators, and without data it would stop there,
        # before the url checks.
        data = MultiDict({'community_name': 'A Name', 'url': url,
                          'description': '', 'posting_warning': '',
                          'theme': '', 'invitations': '0'})
        creator = User()  # the name is checked on the creator's domain: none stamped, so the default
        with app.test_request_context('/', method='POST', data=data):
            login_user(creator)
            form = AddCommunityForm(formdata=data)
            form.theme.choices = [('', 'None')]
            form.languages.choices = []
            accepted = form.validate()
            return accepted, [str(message) for message in form.url.errors]

    @pytest.mark.parametrize('url', ['books\n', 'books ', 'bo oks', 'books!',
                                     'books@host', 'boo/ks', ''])
    def test_a_url_outside_the_charset_is_refused(self, app, db_session, url):
        accepted, messages = self._validated(app, url)

        assert accepted is False
        assert messages != []

    def test_a_hyphen_gets_its_own_message(self, app, db_session):
        accepted, messages = self._validated(app, 'a-b')

        assert accepted is False
        assert any('Use _ instead' in message for message in messages)

    def test_an_ordinary_url_passes_the_charset_rule(self, app, db_session):
        """The form may still refuse for another reason, so only the charset message is checked."""
        accepted, messages = self._validated(app, 'books_99')

        assert not any('letters, numbers, and underscores' in message
                       for message in messages)
