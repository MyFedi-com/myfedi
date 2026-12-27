"""Upstream v1.9.3's admin additions: the mass ban and auto ban pages and their helpers, resetting a member's password,
the votes-without-posting page, and the old silent voters report (emailed, or a weekly page).
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g
from sqlalchemy.exc import ProgrammingError

from app import db
from app.admin.util import email_old_silent_voters_report, get_auto_ban_instance_ids, get_mass_ban_ids
from app.models import ModLog, Site, User
from app.utils import get_setting, set_setting
from tests.factories import (COMMUNITY_ADMINISTRATION, grant_permission, make_admin, make_community, make_instance,
                             make_post, make_post_vote, make_user)
from tests.test_per_domain_html_routes import Visitor
from tests.two_domains import FIRST

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def admin(app, api_baseline, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the forms render form.csrf_token, as in production
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    user = make_user(api_baseline.instance_local, 'overseer', local=True)
    user.verified = True
    user.private_key = 'a key'
    db.session.commit()
    for permission in (*COMMUNITY_ADMINISTRATION, 'administer all users', 'change instance settings', 'ban users'):
        grant_permission(user, permission)
    return SimpleNamespace(user=user, client=Visitor(app, user, FIRST), baseline=api_baseline)


def visitor_flashes(admin):
    with admin.client.client.session_transaction(base_url=admin.client.base) as sess:
        return [message for _, message in sess.get('_flashes', [])]


# ----------------------------------------------------------------------------------------------------------------------
# get_mass_ban_ids and get_auto_ban_instance_ids
# ----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('typed, expected', [
    (None, []),
    ('', []),
    ('  \n ', []),
    ('a@x.example', ['a@x.example']),
    ('a@x.example\nb@y.example\n\n c@z.example \n', ['a@x.example', 'b@y.example', 'c@z.example']),
    ('a@x.example, b@y.example,,c@z.example', ['a@x.example', 'b@y.example', 'c@z.example']),
    ('a@x.example b@y.example   c@z.example', ['a@x.example', 'b@y.example', 'c@z.example']),
])
def test_mass_ban_ids_split_on_whichever_separator_gives_most(typed, expected):
    assert get_mass_ban_ids(typed) == expected


def test_auto_ban_instance_ids_are_the_known_listed_domains(db_session):
    first = make_instance('one.example')
    second = make_instance('two.example')
    make_instance('three.example')
    assert sorted(get_auto_ban_instance_ids('one.example\ntwo.example\nunknown.example')) == sorted([first.id, second.id])
    assert get_auto_ban_instance_ids('') == []


# ----------------------------------------------------------------------------------------------------------------------
# /admin/users/mass_ban
# ----------------------------------------------------------------------------------------------------------------------

def test_the_mass_ban_page_renders(app, admin):
    response = admin.client.get('/admin/users/mass_ban')
    assert response.status_code == 200 and b'users_to_ban' in response.data


def test_mass_ban_bans_each_listed_account_it_may_and_counts_them(app, admin):
    peer = make_instance('peer.example')
    spammer = make_user(peer, 'spammer')
    troll = make_user(peer, 'troll')
    already = make_user(peer, 'already')
    already.banned = True
    bystander = make_user(peer, 'bystander')
    community = make_community('peergroup', host='peer.example')
    db.session.commit()
    typed = '\n'.join([spammer.ap_profile_id, troll.ap_profile_id, already.ap_profile_id, community.ap_profile_id,
                       'https://peer.example/users/nobody'])

    response = admin.client.post('/admin/users/mass_ban', {'users_to_ban': typed, 'reason': 'spam wave'})

    assert response.status_code == 200
    assert 'Banned 2 users.' in response.get_data(as_text=True)
    assert db.session.get(User, spammer.id).banned and db.session.get(User, troll.id).banned
    assert not db.session.get(User, bystander.id).banned
    assert {(entry.target_user_id, entry.reason) for entry in ModLog.query.filter_by(action='ban_user')} == \
        {(spammer.id, 'spam wave'), (troll.id, 'spam wave')}


def test_mass_ban_passes_over_an_account_this_admin_may_not_ban(app, admin):
    peer = make_instance('peer.example')
    spammer = make_user(peer, 'spammer')
    other_admin = make_admin(make_user(admin.baseline.instance_local, 'boss', local=True))
    other_admin.ap_profile_id = 'https://test.piefed.local/u/boss'
    db.session.commit()

    with patch('app.admin.routes.find_actor_or_create',
               side_effect=lambda ap_id, create_if_not_found: {spammer.ap_profile_id: spammer,
                                                               'boss': other_admin}.get(ap_id)) as finder:
        response = admin.client.post('/admin/users/mass_ban', {'users_to_ban': f'boss {spammer.ap_profile_id}'})

    assert [call.kwargs['create_if_not_found'] for call in finder.call_args_list] == [False, False]
    assert 'Banned 1 users.' in response.get_data(as_text=True)
    assert not db.session.get(User, other_admin.id).banned and db.session.get(User, spammer.id).banned


def test_mass_ban_deleting_content_purges_the_cdn_too(app, admin):
    """The page has no box for the CDN, so an edge must not go on serving what it deleted."""
    spammer = make_user(make_instance('spam.example'), 'spammer')
    db.session.commit()

    with patch('app.shared.user.purge_remote_user_then_delete') as purge:
        admin.client.post('/admin/users/mass_ban', {'users_to_ban': spammer.ap_profile_id, 'purge': 'y'})

    purge.assert_called_once_with(spammer.id, flush=True)


def test_mass_ban_with_nothing_typed_bans_nobody(app, admin):
    response = admin.client.post('/admin/users/mass_ban', {'users_to_ban': ''})
    assert response.status_code == 200
    assert 'Banned' not in response.get_data(as_text=True)


def test_mass_ban_needs_the_permission(app, api_baseline):
    g.admin_ids = []
    nobody = make_user(api_baseline.instance_local, 'nobody', local=True)
    response = Visitor(app, nobody, FIRST).get('/admin/users/mass_ban')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']


# ----------------------------------------------------------------------------------------------------------------------
# /admin/users/auto_ban
# ----------------------------------------------------------------------------------------------------------------------

def test_auto_ban_with_nothing_saved_shows_empty_fields(app, admin):
    response = admin.client.get('/admin/users/auto_ban')
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'peer.example' not in page


def test_auto_ban_saves_known_instances_and_lowercased_keywords(app, admin):
    peer = make_instance('peer.example')
    other = make_instance('other.example')

    response = admin.client.post('/admin/users/auto_ban', {'instances': 'Peer.example\nOTHER.example\nnowhere.example',
                                                            'keywords': 'Spam\nCrypto Scam'})

    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/users')
    assert sorted(get_setting('auto_ban_instances')) == sorted([peer.id, other.id])
    assert get_setting('auto_ban_instances_keywords') == 'spam\ncrypto scam'
    assert 'Saved' in visitor_flashes(admin)


def test_saving_auto_ban_with_no_instances_clears_the_list(app, admin):
    """The instances field is optional; an empty one was get_mass_ban_ids' '' handed to IN (), a 500."""
    set_setting('auto_ban_instances', [make_instance('peer.example').id])

    response = admin.client.post('/admin/users/auto_ban', {'instances': '', 'keywords': ''})

    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/users')
    assert get_setting('auto_ban_instances') == []
    assert get_setting('auto_ban_instances_keywords') == ''


def test_auto_ban_shows_what_is_saved(app, admin):
    peer = make_instance('peer.example')
    set_setting('auto_ban_instances', [peer.id])
    set_setting('auto_ban_instances_keywords', 'spam')

    page = admin.client.get('/admin/users/auto_ban').get_data(as_text=True)

    assert 'peer.example' in page and 'spam' in page


def test_auto_ban_keeps_keywords_with_no_instance_listed(app, admin):
    set_setting('auto_ban_instances', [])
    set_setting('auto_ban_instances_keywords', 'lonely keyword')
    assert 'lonely keyword' in admin.client.get('/admin/users/auto_ban').get_data(as_text=True)


def test_a_refused_auto_ban_shows_what_was_typed_and_saves_nothing(app, admin):
    set_setting('auto_ban_instances_keywords', 'old keyword')
    response = admin.client.post('/admin/users/auto_ban', {'instances': 'typed.example', 'keywords': 'x' * 1001})
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'typed.example' in page and 'old keyword' not in page
    assert get_setting('auto_ban_instances_keywords') == 'old keyword'


# ----------------------------------------------------------------------------------------------------------------------
# /admin/user/<id>/reset_password
# ----------------------------------------------------------------------------------------------------------------------

def test_resetting_a_local_users_password_gives_a_reset_link(app, admin):
    member = admin.baseline.user2
    response = admin.client.post(f'/admin/user/{member.id}/reset_password')
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/admin/user/{member.id}/edit')
    message, = visitor_flashes(admin)
    assert 'valid for 20 minutes' in message and '/auth/reset_password/' in message
    token = message.split('/auth/reset_password/')[1].split('"')[0].split('<')[0].strip()
    assert User.verify_reset_password_token(token).id == member.id


def test_a_remote_users_password_cannot_be_reset(app, admin):
    remote = make_user(make_instance('peer.example'), 'faraway')
    response = admin.client.post(f'/admin/user/{remote.id}/reset_password')
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/admin/user/{remote.id}/edit')
    assert visitor_flashes(admin) == ['Can only reset passwords of local users.']


def test_a_non_admin_may_not_reset_an_admins_password(app, admin):
    boss = make_admin(make_user(admin.baseline.instance_local, 'boss', local=True))
    response = admin.client.post(f'/admin/user/{boss.id}/reset_password')
    assert response.status_code == 302 and 'permission_denied' in response.headers['Location']
    assert visitor_flashes(admin) == []


def test_resetting_a_password_of_nobody_is_a_404(app, admin):
    assert admin.client.post('/admin/user/99999/reset_password').status_code == 404


# ----------------------------------------------------------------------------------------------------------------------
# /admin/votes_without_posting
# ----------------------------------------------------------------------------------------------------------------------

def test_votes_without_posting_lists_a_silent_heavy_voter_only(app, admin):
    peer = make_instance('peer.example')
    community = make_community('talk')
    author = admin.baseline.user2
    silent = make_user(peer, 'silentvoter')
    poster = make_user(peer, 'postingvoter')
    poster.post_count = 3
    light = make_user(peer, 'lightvoter')
    db.session.commit()
    for n in range(20):
        post = make_post(community, author, None, title=f'post {n}')
        make_post_vote(silent, post, 1.0 if n % 2 else -1.0)
        make_post_vote(poster, post, 1.0)
        if n < 5:
            make_post_vote(light, post, 1.0)

    page = admin.client.get('/admin/votes_without_posting').get_data(as_text=True)

    assert 'silentvoter' in page
    assert 'postingvoter' not in page and 'lightvoter' not in page


# ----------------------------------------------------------------------------------------------------------------------
# The old silent voters report
# ----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('debug', [False, True])
def test_the_old_silent_voters_report_is_emailed_to_the_admin(app, admin, monkeypatch, debug):
    monkeypatch.setitem(app.config, 'DEBUG', debug)
    with patch('app.admin.util.send_email') as send:
        response = admin.client.get('/admin/old_silent_voters')
    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/votes')
    assert visitor_flashes(admin) == [f'The report is being generated and will be emailed to {admin.user.email}.']
    send.assert_called_once()
    assert send.call_args.kwargs['recipients'] == [admin.user.email]
    assert 'Old silent voters report' in send.call_args.args[0]
    assert 'Nothing found.' in send.call_args.kwargs['text_body']


def test_the_report_names_communities_with_many_votes_from_long_unseen_accounts(app, admin):
    from datetime import timedelta
    from app.utils import utcnow
    community = make_community('quietplace')
    author = admin.baseline.user2
    peer = make_instance('peer.example')
    ghosts = []
    for n in range(10):
        ghost = make_user(peer, f'ghost{n}')
        ghost.last_seen = utcnow() - timedelta(days=400)
        ghosts.append(ghost)
    db.session.commit()
    for n in range(10):
        post = make_post(community, author, None, title=f'p{n}')
        for ghost in ghosts:
            make_post_vote(ghost, post, 1.0)

    with patch('app.admin.util.send_email') as send:
        email_old_silent_voters_report(admin.user.id)

    body = send.call_args.kwargs['text_body']
    assert '100.00%' in body and 'quietplace' in body


@pytest.mark.parametrize('case', ['missing', 'no email'])
def test_the_report_goes_to_nobody_without_an_address(app, admin, case):
    user_id = 99999
    if case == 'no email':
        admin.user.email = ''
        db.session.commit()
        user_id = admin.user.id
    with patch('app.admin.util.send_email') as send:
        assert email_old_silent_voters_report(user_id) is None
    send.assert_not_called()


def test_a_failing_report_query_is_raised_not_mailed(app, admin):
    with patch('app.admin.util.sql_file', return_value='SELECT nonsense FROM no_such_table'), \
            patch('app.admin.util.send_email') as send:
        with pytest.raises(ProgrammingError):
            email_old_silent_voters_report(admin.user.id)
    send.assert_not_called()


def test_the_weekly_old_silent_voters_page_renders(app, admin):
    response = admin.client.get('/admin/old_silent_voters_weekly')
    assert response.status_code == 200
    assert 'in the last week' in response.get_data(as_text=True)
