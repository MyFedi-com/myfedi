"""`flask lemmy-import`: a Lemmy admin becomes an admin here, through the built-in Admin role.

The Lemmy database is stood in by an engine whose queries answer from a script: one per query the command makes, in
order, and no rows for any query past the script's end.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import current_app

from app import cli, db
from app.cli import actor_id_to_ap_id
from app.models import Community, Role, User
from tests.factories import admin_role, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def commands(app, db_session):
    cli.register(app)   # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner()


def lemmy_person(person_id, name, *, admin, email='lemmy@example.com', instance_id=1):
    """A row of the import's query for local users."""
    return SimpleNamespace(person_id=person_id, name=name, display_name=None, avatar=None, bio='', published=None,
                           updated=None, actor_id=f'https://lemmy.example/u/{name}', banned=False, deleted=False,
                           private_key=None, public_key=None, matrix_user_id=None, bot_account=False,
                           ban_expires=None, instance_id=instance_id, email=email,
                           password_encrypted='hash' if email else None, email_verified=True, admin=admin,
                           totp_2fa_secret=None)


class ScriptedLemmy:
    """An engine whose connection answers each query with the next list in `answers`, then with no rows."""

    def __init__(self, *answers):
        self.answers = list(answers)

    @contextmanager
    def connect(self):
        yield self

    def execute(self, _query):
        return self.answers.pop(0) if self.answers else []


def run_import(commands, *answers):
    """Run the import over `answers`, the rows of each query after the connection check, and return its result."""
    lemmy = ScriptedLemmy([], *answers)  # the connection check's SELECT 1
    with patch('app.cli.create_engine', return_value=lemmy):
        result = commands.invoke(args=['lemmy-import'], input='postgresql://lemmy@localhost/lemmy\n')
    assert result.exception is None, result.output
    return result


def test_a_lemmy_admin_is_given_the_built_in_admin_role(commands):
    make_instance(current_app.config['SERVER_NAME'], software='piefed')
    make_user(None, 'founder', local=True)
    admin_role()
    db.session.commit()

    run_import(commands, [], [lemmy_person(50, 'lemmyadmin', admin=True), lemmy_person(51, 'lemmyuser', admin=False)])

    db.session.expire_all()
    assert db.session.get(User, 50).is_admin()
    assert not db.session.get(User, 51).is_admin()
    assert [role.name for role in db.session.get(User, 50).roles] == [Role.admin().name]


@pytest.mark.parametrize('actor_id,handle', [
    ('https://lemmy.example/u/alice', 'alice@lemmy.example'),
    ('https://lemmy.example/c/news', 'news@lemmy.example'),
    ('https://lemmy.example/u/alice/', 'alice@lemmy.example'),
])
def test_an_actor_url_becomes_its_handle(actor_id, handle):
    """The name is the last part of the path, also with a trailing slash."""
    assert actor_id_to_ap_id(actor_id) == handle


def test_a_user_already_here_is_updated_and_made_an_admin(commands):
    """The import can be run again: a person it has seen before is updated in place."""
    make_instance(current_app.config['SERVER_NAME'], software='piefed')
    make_user(None, 'founder', local=True)
    admin_role()
    existing = make_user(None, 'before', local=True)
    db.session.commit()

    run_import(commands, [], [lemmy_person(existing.id, 'after', admin=True)])

    db.session.expire_all()
    updated = db.session.get(User, existing.id)
    assert (updated.user_name, updated.instance_id, updated.is_admin()) == ('after', 1, True)


def test_an_imported_communitys_members_are_counted(commands):
    """Two follow it and one of them moderates it too, whose membership is one row."""
    make_instance(current_app.config['SERVER_NAME'], software='piefed')
    make_user(None, 'founder', local=True)
    admin_role()
    db.session.commit()
    community = SimpleNamespace(
        id=70, name='news', title='News', description='', published=None, updated=None, deleted=False, removed=False,
        nsfw=False, actor_id='https://test.piefed.local/c/news', local=True, private_key=None, public_key=None,
        icon=None, banner=None, inbox_url=None, shared_inbox_url=None, followers_url=None, moderators_url=None,
        featured_url=None, visibility=None, posting_restricted_to_mods=False, hidden=False, instance_id=1)

    run_import(commands, [], [lemmy_person(50, 'one', admin=False), lemmy_person(51, 'two', admin=False, email='b@example.com')],
               [community], [SimpleNamespace(person_id=person, community_id=70) for person in (50, 51)],
               [SimpleNamespace(person_id=51, community_id=70)])

    db.session.expire_all()
    imported = db.session.get(Community, 70)
    assert (imported.subscriptions_count, imported.total_subscriptions_count) == (2, 2)
