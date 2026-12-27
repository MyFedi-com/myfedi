"""The small admin and developer commands of app/cli.py that no job script runs: translations, key generation, lifting
a federation pause, archiving, space usage, vote-manipulation and alt-account reports, the community notification
migration and the cross-host actor audit.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import cli, db
from app.constants import NOTIF_COMMUNITY
from app.models import CommunityMember, NotificationSubscription, User, utcnow
from tests.factories import make_community, make_community_member, make_instance, make_user


@pytest.fixture
def commands(app, db_session):
    """`invoke` runs a command, fails the test if it raises, and returns its output; `runner` is for commands that
    should fail.
    """
    cli.register(app)
    runner = app.test_cli_runner()

    def invoke(*args):
        result = runner.invoke(args=list(args))
        assert result.exception is None, result.exception
        return result.output
    return SimpleNamespace(invoke=invoke, runner=runner)


@pytest.mark.parametrize('args, expected', [
    (['translate', 'init', 'eo'], ['pybabel extract -F babel.cfg -k _l -o messages.pot .',
                                   'pybabel init -i messages.pot -d app/translations -l eo']),
    (['translate', 'update'], ['pybabel extract -F babel.cfg -k _l -o messages.pot .',
                               'pybabel update -i messages.pot -d app/translations']),
    (['translate', 'compile'], ['pybabel compile -d app/translations']),
])
def test_translation_commands_run_pybabel(commands, monkeypatch, args, expected):
    ran, removed = [], []
    monkeypatch.setattr(cli.os, 'system', lambda command: ran.append(command) or 0)
    monkeypatch.setattr(cli.os, 'remove', removed.append)

    commands.invoke(*args)

    assert ran == expected
    assert removed == (['messages.pot'] if args[1] != 'compile' else [])


@pytest.mark.parametrize('args, failing, message', [
    (['translate', 'init', 'eo'], 'pybabel extract', 'extract command failed'),
    (['translate', 'init', 'eo'], 'pybabel init', 'init command failed'),
    (['translate', 'update'], 'pybabel extract', 'extract command failed'),
    (['translate', 'update'], 'pybabel update', 'update command failed'),
    (['translate', 'compile'], 'pybabel compile', 'compile command failed'),
])
def test_a_failing_pybabel_step_stops_the_command(commands, monkeypatch, args, failing, message):
    monkeypatch.setattr(cli.os, 'system', lambda command: 1 if command.startswith(failing) else 0)
    monkeypatch.setattr(cli.os, 'remove', lambda path: pytest.fail('nothing to remove after a failure'))

    result = commands.runner.invoke(args=args)

    assert isinstance(result.exception, RuntimeError) and str(result.exception) == message


def test_keys_prints_a_new_pem_pair(commands):
    output = commands.invoke('keys')

    assert '-----BEGIN PRIVATE KEY-----' in output and '-----BEGIN PUBLIC KEY-----' in output


def test_admin_keys_replaces_user_ones_keys(commands):
    instance = make_instance('test.piefed.local', software='piefed')
    admin = make_user(instance, 'admin', local=True, with_keys=True)
    old = admin.private_key

    assert 'Admin keys have been reset' in commands.invoke('admin-keys')

    db.session.expire_all()
    admin = db.session.get(User, admin.id)
    assert admin.private_key != old and admin.public_key.startswith('-----BEGIN PUBLIC KEY-----')


def test_reopen_lifts_a_federation_pause_within_a_second(commands, monkeypatch):
    calls = []
    monkeypatch.setattr(cli.app_pkg, 'redis_client', SimpleNamespace(set=lambda *a, **k: calls.append((a, k))))

    assert 'Done' in commands.invoke('reopen')

    assert calls == [(('pause_federation', '666'), {'ex': 1})]


def test_archive_old_posts_runs_the_archiver(commands, monkeypatch):
    ran = []
    monkeypatch.setattr(cli, 'archive_old_posts', lambda: ran.append(True))

    assert 'Done' in commands.invoke('archive-old-posts')
    assert ran == [True]


def test_spaceusage_lists_accounts_with_files_and_content(commands, monkeypatch):
    instance = make_instance('test.piefed.local', software='piefed')
    heavy, empty, idle = (make_user(instance, name, local=True) for name in ('heavy', 'empty', 'idle'))
    sizes = {heavy.id: (2048, 3), empty.id: (0, 5), idle.id: (100, 0)}
    monkeypatch.setattr(User, 'filesize', lambda self: sizes[self.id][0])
    monkeypatch.setattr(User, 'num_content', lambda self: sizes[self.id][1])

    output = commands.invoke('spaceusage')

    assert output.splitlines() == [f'{heavy.id},"{heavy.ap_id}",2048,3']


def test_detect_vote_manipulation_reports_two_accounts_voting_alike(commands, monkeypatch):
    instance = make_instance('test.piefed.local', software='piefed')
    alike = [make_user(instance, name, local=True) for name in ('one', 'two')]
    other, quiet, away = (make_user(instance, name, local=True) for name in ('other', 'quiet', 'away'))
    for user in (*alike, other, quiet):
        user.last_seen = utcnow()
    away.last_seen = utcnow() - timedelta(days=8)  # more than a week ago, so not checked
    db.session.commit()
    votes = {alike[0].id: range(20), alike[1].id: range(20), other.id: range(100, 120), quiet.id: range(5),
             away.id: range(20)}
    for module in ('app.cli', 'app.utils'):
        monkeypatch.setattr(f'{module}.recently_upvoted_posts', lambda user_id: list(votes[user_id]))
        monkeypatch.setattr(f'{module}.recently_upvoted_post_replies', lambda user_id: [])
    monkeypatch.setattr('app.utils.user2_cache', {})

    output = commands.invoke('detect_vote_manipulation')

    pairs = [line.split(' votes the same as ') for line in output.splitlines() if 'votes the same as' in line]
    assert [sorted(pair) for pair in pairs] == [sorted(user.link() for user in alike)]  # users come in no set order


def test_find_alt_accounts_lists_same_name_accounts_elsewhere(commands, tmp_path):
    home, elsewhere, third = (make_instance(domain) for domain in ('home.example', 'other.example', 'third.example'))
    make_user(home, 'alice')
    make_user(elsewhere, 'Alice')
    stale = make_user(third, 'alice')
    stale.ap_profile_id = None   # an old row with only ap_id
    make_user(elsewhere, 'bob')
    db.session.commit()
    authors = tmp_path / 'authors.txt'
    authors.write_text('https://home.example/u/alice\n\n@bob@other.example\nnot an author\n')

    output = commands.invoke('find-alt-accounts', str(authors))

    assert output.splitlines() == ['https://home.example/u/alice', '  alice@third.example',
                                   '  https://other.example/users/Alice']


def test_find_alt_accounts_with_no_authors_says_so(commands, tmp_path):
    authors = tmp_path / 'authors.txt'
    authors.write_text('nothing here\n')

    assert 'No authors found in' in commands.invoke('find-alt-accounts', str(authors))


def test_migrate_community_notifs_subscribes_members_who_asked_for_new_posts(commands):
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'founder', local=True)   # user 1 founds the community
    community = make_community('general')
    wants, banned, quiet = (make_user(instance, name, local=True) for name in ('wants', 'banned', 'quiet'))
    for user in (wants, banned, quiet):
        make_community_member(user, community)
    for member in CommunityMember.query.all():
        member.notify_new_posts = member.user_id in (wants.id, banned.id)
        member.is_banned = member.user_id == banned.id
    db.session.commit()

    assert 'Done' in commands.invoke('migrate_community_notifs')

    assert [(s.user_id, s.entity_id, s.type) for s in NotificationSubscription.query.all()] == \
        [(wants.id, community.id, NOTIF_COMMUNITY)]


@pytest.mark.parametrize('found', [[], [('User', 7, 'https://a.example/u/x', 'b.example')]])
@pytest.mark.parametrize('unhosted', [[], [('User', 1, 'ap_profile_id', 'https://127.0.0.1:8030/u/admin')]])
def test_audit_cross_host_actors_prints_what_it_finds(commands, monkeypatch, found, unhosted):
    monkeypatch.setattr(cli, 'find_cross_host_actors', lambda session: found)
    monkeypatch.setattr(cli, 'find_unhosted_local_actors', lambda session: unhosted)

    output = commands.invoke('audit-cross-host-actors')

    if not found and not unhosted:
        assert output.strip() == 'No cross-host actor rows found.'
        return
    assert ("1 row(s) with a profile host that disagrees with ap_domain:" in output) is bool(found)
    assert ("  User id=7: ap_profile_id='https://a.example/u/x' ap_domain='b.example'" in output) is bool(found)
    assert ("1 local row(s) with a URL on no domain of ours:" in output) is bool(unhosted)
    assert ("  User id=1: ap_profile_id='https://127.0.0.1:8030/u/admin'" in output) is bool(unhosted)
    assert 'No cross-host actor rows found.' not in output
