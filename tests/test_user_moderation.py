"""Reporting, blocking, banning and deleting an account from its profile, and deleting your own.

The `user_moderation_env` fixture gives a client signed in as `viewer`, and `founder`, `viewer` and `target`. A local
account is looked up by its `ap_profile_id`, which registration sets and the factory does not.
"""
from unittest.mock import patch

import pytest

from app import db
from app.constants import REPORT_TYPE_USER
from app.models import (Community, CommunityMember, Instance, Notification,
                        Report, Role, Site, User, UserBlock, role_grant)
from tests.factories import (grant_permission, make_community,
                             make_community_member, make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')


def instance(domain='test.piefed.local', software='piefed'):
    """The row for `domain`, made once and then reused."""
    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    """Sign `user` in on `client`."""
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A CSRF token for `client`'s session; without one a POST is a 400."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def as_user(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    login(client, user)
    return client


def resolvable(user):
    """`user` with the `ap_profile_id` that registration sets, so that /u/<name> finds the account."""
    user.ap_profile_id = f'https://test.piefed.local/u/{user.user_name}'
    db.session.commit()
    return user


def a_remote_user(name='remote', host='other.example'):
    """A remote account that can be named by its handle, with the `ap_domain` that the factory leaves out."""
    other = Instance.query.filter_by(domain=host).first() or make_instance(
        host, software='piefed')
    user = make_user(other, name)
    user.ap_domain = host
    db.session.commit()
    return user


def moderator_of_users(user):
    """`user` with the permission to ban users."""
    grant_permission(user, 'ban users')
    db.session.commit()
    return user


def report_payload(token, **overrides):
    """A complete submission of the report form."""
    data = {'reasons': ['1'], 'description': 'spam', 'report_remote': 'y',
            'submit': 'Report', 'csrf_token': token}
    data.update(overrides)
    return data


def test_a_profile_can_be_reported(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/report',
                           data=report_payload(token))

    assert response.status_code == 302
    report = Report.query.one()
    assert report.suspect_user_id == target.id
    assert report.reporter_id == viewer.id
    assert report.type == REPORT_TYPE_USER
    assert report.description == 'spam'
    db.session.refresh(target)
    assert target.reports == 1


@pytest.mark.parametrize('ticked', [True, False])
def test_a_remote_persons_server_is_told_of_a_report_when_asked(app, user_moderation_env, monkeypatch, ticked):
    """Only when the box on the form is ticked."""
    tasks = []
    monkeypatch.setattr('app.shared.user.task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    client, _founder, viewer, _target = user_moderation_env
    target = a_remote_user('far_target')
    data = report_payload(csrf(app, client))
    if not ticked:
        del data['report_remote']
    client.post(f'/u/{target.ap_id}/report', data=data)
    assert Report.query.one().suspect_user_id == target.id
    assert tasks == ([('report_person', {'user_id': viewer.id, 'reported_id': target.id,
                                         'summary': 'Breaks community rules - spam'})] if ticked else [])


def test_reporting_notifies_every_admin(app, user_moderation_env):
    """This is why a banned account must not be able to report."""
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/report', data=report_payload(token))

    notifications = Notification.query.filter_by(user_id=founder.id).all()
    assert len(notifications) == 1
    assert notifications[0].title == 'Reported user'
    db.session.refresh(founder)
    assert founder.unread_notifications == 1


def test_a_banned_account_cannot_report(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    viewer.banned = True
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/report',
                           data=report_payload(token))

    assert response.status_code == 302
    assert Report.query.count() == 0
    assert Notification.query.count() == 0


def test_you_cannot_report_yourself(app, user_moderation_env):
    """Every report notifies the admins and raises `user.reports`, which the admin queue reads."""
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        response = client.post(f'/u/{viewer.user_name}/report',
                               data=report_payload(token))

    assert response.status_code == 302
    assert Report.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot report yourself' in messages


def test_reporting_a_user_with_no_instance_row(app, user_moderation_env):
    """`User.instance_id` is nullable, so there may be no domain to record."""
    client, founder, viewer, target = user_moderation_env
    target.instance_id = None
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/report',
                           data=report_payload(token))

    assert response.status_code == 302
    report = Report.query.one()
    assert report.targets['source_instance_domain'] is None


def test_a_banned_user_cannot_be_reported(app, user_moderation_env):
    """The lookup refuses: it finds a banned local account only for the unban route."""
    client, founder, viewer, target = user_moderation_env
    target.banned = True
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/report',
                           data=report_payload(token))

    assert response.status_code == 404
    assert Report.query.count() == 0


def test_a_user_whose_reports_are_ignored_says_so(app, user_moderation_env):
    """A moderator sets `user.reports` to -1 to say that no further reports are needed."""
    client, founder, viewer, target = user_moderation_env
    target.reports = -1
    db.session.commit()

    with patch('app.user.routes.flash') as flashed:
        with patch('app.user.routes.render_template', return_value='rendered'):
            client.get(f'/u/{target.user_name}/report')

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'no further reports are necessary' in messages


def test_a_report_for_an_ignored_user_is_not_stored(app, user_moderation_env):
    """Checked again on submission; the message on the form does not stop a POST."""
    client, founder, viewer, target = user_moderation_env
    target.reports = -1
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/report',
                           data=report_payload(token))

    assert response.status_code == 302
    assert Report.query.count() == 0


def test_the_report_form_defaults_to_forwarding(app, user_moderation_env):
    """A report about a remote account is of use to the instance that hosts it, so the box starts ticked."""
    client, founder, viewer, target = user_moderation_env

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/u/{target.user_name}/report')

    assert render.call_args.kwargs['form'].report_remote.data is True


def test_reporting_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env

    response = client.get('/u/nobody/report')

    assert response.status_code == 404


def test_a_remote_profile_can_be_reported_by_handle(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    remote = a_remote_user()
    token = csrf(app, client)

    response = client.post('/u/remote@other.example/report',
                           data=report_payload(token))

    assert response.status_code == 302
    assert Report.query.one().suspect_user_id == remote.id


def test_blocking_a_remote_users_instance(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    remote = a_remote_user()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance') as block:
        response = client.post('/u/remote@other.example/block_instance',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert block.call_args.args[0] == remote.instance_id


def test_you_cannot_block_your_own_instance(app, user_moderation_env):
    """A local profile's instance is this one, so the block would hide the whole site from the caller."""
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance') as block:
        with patch('app.user.routes.flash') as flashed:
            response = client.post(f'/u/{target.user_name}/block_instance',
                                   data={'csrf_token': token})

    assert response.status_code == 302
    assert block.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot block this instance' in messages


def test_blocking_the_instance_of_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post('/u/nobody/block_instance',
                           data={'csrf_token': token})

    assert response.status_code == 404


def test_blocking_an_instance_from_htmx_redirects_home(app, user_moderation_env):
    """htmx is answered with `HX-Redirect`, not a 302. The profile it came from is about to be hidden, so the reader
    goes home.
    """
    client, founder, viewer, target = user_moderation_env
    a_remote_user()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance'):
        response = client.post('/u/remote@other.example/block_instance',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true',
                                        'HX-Current-Url': 'https://test.piefed.local/u/remote@other.example'})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == '/home'


def test_blocking_an_instance_from_elsewhere_stays_put(app, user_moderation_env):
    """A page that is not about that instance keeps the reader where they were."""
    client, founder, viewer, target = user_moderation_env
    a_remote_user()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance'):
        response = client.post('/u/remote@other.example/block_instance',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true',
                                        'HX-Current-Url': 'https://test.piefed.local/c/general'})

    assert response.headers['HX-Redirect'] == 'https://test.piefed.local/c/general'


def test_blocking_a_person(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/block',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert UserBlock.query.filter_by(blocker_id=viewer.id,
                                     blocked_id=target.id).count() == 1


def test_blocking_someone_twice_stores_one_block(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/block', data={'csrf_token': token})
    client.post(f'/u/{target.user_name}/block', data={'csrf_token': token})

    assert UserBlock.query.filter_by(blocker_id=viewer.id,
                                     blocked_id=target.id).count() == 1


def test_blocking_someone_drops_their_notification_subscriptions(app, user_moderation_env):
    from app.models import NotificationSubscription

    client, founder, viewer, target = user_moderation_env
    db.session.add(NotificationSubscription(user_id=target.id,
                                            entity_id=viewer.id, type=0,
                                            name='a subscription'))
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/block', data={'csrf_token': token})

    assert NotificationSubscription.query.count() == 0


def test_you_cannot_block_yourself(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        client.post(f'/u/{viewer.user_name}/block', data={'csrf_token': token})

    assert UserBlock.query.count() == 0
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot block yourself' in messages


def test_blocking_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post('/u/nobody/block', data={'csrf_token': token})

    assert response.status_code == 404


def test_unblocking_a_person(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    db.session.add(UserBlock(blocker_id=viewer.id, blocked_id=target.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert UserBlock.query.count() == 0


def test_unblocking_someone_who_is_not_blocked(app, user_moderation_env):
    """The message is the same either way, so the surviving row is what shows that nothing was deleted."""
    client, founder, viewer, target = user_moderation_env
    other_block = UserBlock(blocker_id=target.id, blocked_id=viewer.id)
    db.session.add(other_block)
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/unblock', data={'csrf_token': token})

    assert UserBlock.query.count() == 1


def test_you_cannot_unblock_yourself(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        client.post(f'/u/{viewer.user_name}/unblock',
                    data={'csrf_token': token})

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot unblock yourself' in messages


def test_unblocking_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post('/u/nobody/unblock', data={'csrf_token': token})

    assert response.status_code == 404


@pytest.mark.parametrize('current_url, expected', [
    ('https://test.piefed.local/user/settings', 'https://test.piefed.local/user/settings'),
    ('https://test.piefed.local/c/general', '/home'),
])
def test_blocking_from_htmx_decides_where_to_land(app, user_moderation_env, current_url,
                                                  expected):
    """From the settings page the reader stays there; from a page that may lose its content they go home."""
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/block',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': current_url})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == expected


def test_unblocking_from_htmx_stays_put(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    db.session.add(UserBlock(blocker_id=viewer.id, blocked_id=target.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/unblock',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': 'https://test.piefed.local/user/settings'})

    assert response.headers['HX-Redirect'] == 'https://test.piefed.local/user/settings'


def test_a_moderator_can_open_the_ban_form(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get(f'/u/{target.user_name}/ban')

    assert response.status_code == 200
    assert render.call_args.kwargs['user'].id == target.id


def test_the_ban_form_opens_with_both_boxes_ticked(app, user_moderation_env):
    """The usual case is a spam account whose content should go with it."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    grant_permission(viewer, 'manage users')
    target.ip_address = '203.0.113.5'
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/u/{target.user_name}/ban')

    form = render.call_args.kwargs['form']
    assert form.ip_address.data is True
    assert form.purge.data is True


def test_purging_is_disabled_without_the_permission(app, user_moderation_env):
    """Deleting an account's content needs 'manage users', a permission beyond the one to ban."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/u/{target.user_name}/ban')

    form = render.call_args.kwargs['form']
    assert form.purge.data is False
    assert form.purge.render_kw == {'disabled': True}


def test_banning_an_ip_is_disabled_when_there_is_none(app, user_moderation_env):
    """The box would otherwise do nothing and not say so."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    target.ip_address = None
    db.session.commit()

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        client.get(f'/u/{target.user_name}/ban')

    form = render.call_args.kwargs['form']
    assert form.ip_address.data is False
    assert form.ip_address.render_kw == {'disabled': True}


def test_submitting_the_ban_form_bans(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    token = csrf(app, client)

    with patch('app.shared.user.ban_user') as ban:
        response = client.post(f'/u/{target.user_name}/ban',
                               data={'reason': 'spam', 'submit': 'Ban',
                                     'csrf_token': token})

    assert response.status_code == 302
    assert ban.call_args.args[0].person_id == target.id


def test_you_cannot_ban_yourself(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    token = csrf(app, client)

    with patch('app.shared.user.ban_user') as ban:
        with patch('app.user.routes.flash') as flashed:
            response = client.post(f'/u/{viewer.user_name}/ban',
                                   data={'reason': 'spam', 'submit': 'Ban',
                                         'csrf_token': token})

    assert response.status_code == 302
    assert ban.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot ban yourself' in messages


def make_admin(user):
    """`user` with the built-in Admin role, which is what `User.is_admin()` looks for."""
    role = Role.query.filter_by(name='Admin').first() or Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return user


def test_a_moderator_cannot_ban_an_administrator(app, user_moderation_env):
    """Only an admin may ban an admin, on the web as through the API."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    make_admin(target)
    token = csrf(app, client)

    with patch('app.shared.user.ban_user') as ban:
        with patch('app.user.routes.flash') as flashed:
            response = client.post(f'/u/{target.user_name}/ban',
                                   data={'reason': 'spam', 'submit': 'Ban',
                                         'csrf_token': token})

    assert response.status_code == 302
    assert ban.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot ban an administrator' in messages


def test_an_administrator_can_ban_another(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(make_admin(viewer))  # a real Admin role carries 'ban users'
    make_admin(target)
    token = csrf(app, client)

    with patch('app.shared.user.ban_user') as ban:
        client.post(f'/u/{target.user_name}/ban',
                    data={'reason': 'spam', 'submit': 'Ban', 'csrf_token': token})

    assert ban.call_args.args[0].person_id == target.id


def test_nobody_can_ban_user_1(app, user_moderation_env):
    """Not even another admin."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(make_admin(viewer))
    token = csrf(app, client)

    with patch('app.shared.user.ban_user') as ban:
        response = client.post(f'/u/{founder.user_name}/ban',
                               data={'reason': 'spam', 'submit': 'Ban',
                                     'csrf_token': token})

    assert response.status_code == 302
    assert ban.call_args is None


def test_someone_without_the_permission_cannot_ban(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env

    response = client.get(f'/u/{target.user_name}/ban')

    assert response.status_code == 401


def test_banning_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)

    response = client.get('/u/nobody/ban')

    assert response.status_code == 404


def test_unbanning_a_user(app, user_moderation_env):
    """The ordinary lookup leaves banned accounts out, so this route must ask for them."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    target.banned = True
    db.session.commit()
    token = csrf(app, client)

    with patch('app.shared.user.unban_user') as unban:
        response = client.post(f'/u/{target.user_name}/unban',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert unban.call_args.args[0] == {'person_id': target.id}


def test_you_cannot_unban_yourself(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    token = csrf(app, client)

    with patch('app.shared.user.unban_user') as unban:
        with patch('app.user.routes.flash') as flashed:
            client.post(f'/u/{viewer.user_name}/unban',
                        data={'csrf_token': token})

    assert unban.call_args is None
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot unban yourself' in messages


def test_someone_without_the_permission_cannot_unban(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    target.banned = True
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/unban',
                           data={'csrf_token': token})

    assert response.status_code == 401


def test_unbanning_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    token = csrf(app, client)

    response = client.post('/u/nobody/unban', data={'csrf_token': token})

    assert response.status_code == 404


def test_an_administrator_can_delete_an_account(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/delete',
                           data={'csrf_token': token})

    assert response.status_code == 302
    db.session.refresh(target)
    assert target.deleted is True
    assert target.banned is True
    assert target.deleted_by == viewer.id


def test_deleting_an_account_is_recorded_in_the_modlog(app, user_moderation_env):
    from app.models import ModLog

    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/delete', data={'csrf_token': token})

    assert ModLog.query.filter_by(action='delete_user').count() == 1


def test_the_first_account_cannot_be_deleted(app, user_moderation_env):
    """User 1 is the instance's first administrator. A manager who is no admin is stopped by the general rule that only
    an admin acts on an admin.
    """
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/u/{founder.user_name}/delete', data={'csrf_token': token})

    db.session.refresh(founder)
    assert founder.deleted is False


def test_not_even_an_admin_can_delete_the_first_account(app, user_moderation_env):
    """An admin passes that general rule, so this reaches the route's own check for user 1."""
    client, founder, viewer, target = user_moderation_env
    make_admin(viewer)
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        response = client.post(f'/u/{founder.user_name}/delete?redirect=/admin/users', data={'csrf_token': token})

    assert response.status_code == 302 and response.headers['Location'].endswith('/admin/users')
    assert [call.args[0] for call in flashed.call_args_list] == ['This user cannot be deleted.']
    db.session.refresh(founder)
    assert founder.deleted is False and founder.banned is False


def test_you_cannot_delete_yourself_from_here(app, user_moderation_env):
    """There is a separate route for that, and it asks for confirmation."""
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        client.post(f'/u/{viewer.user_name}/delete',
                    data={'csrf_token': token})

    db.session.refresh(viewer)
    assert viewer.deleted is False
    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'cannot delete yourself' in messages


def test_deleting_a_remote_instance_admin_says_so(app, user_moderation_env):
    """`is_instance_admin` is patched because only the warning is under test."""
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    remote = a_remote_user()
    remote.instance_id = Instance.query.filter_by(
        domain='other.example').first().id
    db.session.commit()
    token = csrf(app, client)

    with patch('app.models.User.is_instance_admin', return_value=True):
        with patch('app.user.routes.flash') as flashed:
            client.post('/u/remote@other.example/delete',
                        data={'csrf_token': token})

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'remote instance admin' in messages


def test_someone_without_the_permission_cannot_delete_an_account(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post(f'/u/{target.user_name}/delete',
                           data={'csrf_token': token})

    assert response.status_code == 401
    db.session.refresh(target)
    assert target.deleted is False


def test_deleting_an_unknown_profile_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    response = client.post('/u/nobody/delete', data={'csrf_token': token})

    assert response.status_code == 404


def test_deleting_your_own_account(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.send_deletion_requests') as requests:
        response = client.post('/delete_account',
                               data={'submit': 'Delete',
                                     'csrf_token': token})

    assert response.status_code == 302
    db.session.refresh(viewer)
    assert viewer.banned is True
    assert viewer.email == f'deleted_{viewer.id}@deleted.com'
    assert viewer.deleted_by == viewer.id
    assert requests.delay.call_args.args == (viewer.id,)


def test_deleting_your_own_account_logs_you_out(app, user_moderation_env):
    """The account is banned and not removed at once, so a surviving session could still read as them. A page that needs
    a login shows whether it did.
    """
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    with patch('app.user.routes.send_deletion_requests'):
        client.post('/delete_account',
                    data={'submit': 'Delete', 'csrf_token': token})

    after = client.get('/user/settings')

    assert after.status_code == 302
    assert '/auth/login' in after.headers['Location']


def test_the_first_account_cannot_delete_itself(app, user_moderation_env):
    """Refused on the POST and not only on the form, which a direct POST never sees."""
    client, founder, viewer, target = user_moderation_env
    admin = as_user(app, founder)
    token = csrf(app, admin)

    with patch('app.user.routes.send_deletion_requests') as requests:
        response = admin.post('/delete_account',
                              data={'submit': 'Delete', 'csrf_token': token})

    assert response.status_code == 302
    db.session.refresh(founder)
    assert founder.banned is False
    assert founder.email == 'founder@example.com'
    assert requests.delay.call_args is None


def test_the_first_account_is_refused_the_form_too(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    admin = as_user(app, founder)

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = admin.get('/delete_account')

    assert response.status_code == 302
    assert render.call_args is None


def test_the_deletion_form_is_shown_to_everyone_else(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env

    with patch('app.user.routes.render_template',
               return_value='rendered') as render:
        response = client.get('/delete_account')

    assert response.status_code == 200
    # The template, not the user: `current_user` is a LocalProxy, and after the request the captured one answers None.
    assert render.call_args.args[0] == 'user/delete_account.html'


def test_the_deletion_task_unsubscribes_and_federates(app, user_moderation_env):
    """A Delete goes to every instance that is neither dormant nor gone."""
    from app.user.routes import send_deletion_requests

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    make_community_member(viewer, community)
    other = make_instance('other.example', software='piefed')
    other.inbox = 'https://other.example/inbox'
    dormant = make_instance('dormant.example', software='piefed')
    dormant.inbox = 'https://dormant.example/inbox'
    dormant.dormant = True
    db.session.commit()

    with patch('app.user.routes.unsubscribe_from_community') as unsubscribe:
        with patch('app.user.routes.send_post_request') as send:
            with patch('app.models.Instance.online', return_value=True):
                send_deletion_requests(viewer.id)

    assert unsubscribe.call_args.args[0].id == community.id
    assert [call.args[0] for call in send.call_args_list] == [
        'https://other.example/inbox']
    db.session.refresh(viewer)
    assert viewer.deleted is True


def test_the_deletion_task_survives_a_missing_user(app, user_moderation_env):
    """The row may be gone by the time the queued task runs."""
    from app.user.routes import send_deletion_requests

    client, founder, viewer, target = user_moderation_env

    with patch('app.user.routes.send_post_request') as send:
        send_deletion_requests(9999)

    assert send.call_args is None


def test_deleting_an_account_with_role_permissions_says_so(app, user_moderation_env):
    """The deletion removes the account's roles, so the route must read them first."""
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    grant_permission(target, 'change instance settings')   # a role holder; not an Admin, whom only an Admin deletes
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        client.post(f'/u/{target.user_name}/delete',
                    data={'csrf_token': token})

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'role permissions' in messages


def test_deleting_an_ordinary_account_says_nothing_extra(app, user_moderation_env):
    """Neither warning for an account with no role and no instance-admin flag."""
    client, founder, viewer, target = user_moderation_env
    grant_permission(viewer, 'manage users')
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.flash') as flashed:
        client.post(f'/u/{target.user_name}/delete',
                    data={'csrf_token': token})

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'role permissions' not in messages
    assert 'instance admin' not in messages


@pytest.mark.parametrize('path, extra, blocked_before, blocked_after', [
    ('ban', {'reason': 'spam', 'submit': 'Ban'}, False, False),
    ('block', {}, False, True),
    ('unblock', {}, True, False),
])
def test_a_remote_handle_resolves_for_every_action(app, user_moderation_env, path, extra,
                                                   blocked_before, blocked_after):
    """A handle, name@host, is looked up in a branch of its own; the action must reach that remote account."""
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    remote = a_remote_user()
    if blocked_before:
        db.session.add(UserBlock(blocker_id=viewer.id, blocked_id=remote.id))
        db.session.commit()
    token = csrf(app, client)
    data = {'csrf_token': token}
    data.update(extra)

    with patch('app.shared.user.ban_user') as banned:
        response = client.post(f'/u/remote@other.example/{path}', data=data)

    assert response.status_code == 302
    assert UserBlock.query.filter_by(blocker_id=viewer.id, blocked_id=remote.id).count() == int(blocked_after)
    assert [call.args[0].person_id for call in banned.call_args_list] == ([remote.id] if path == 'ban' else [])


def test_unbanning_a_remote_account_by_handle(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    moderator_of_users(viewer)
    remote = a_remote_user()
    remote.banned = True
    db.session.commit()
    token = csrf(app, client)

    with patch('app.shared.user.unban_user') as unban:
        response = client.post('/u/remote@other.example/unban',
                               data={'csrf_token': token})

    assert response.status_code == 302
    assert unban.call_args.args[0] == {'person_id': remote.id}


def test_blocking_an_instance_from_its_own_page_goes_home(app, user_moderation_env):
    """The reader is on a page of the blocked instance itself."""
    client, founder, viewer, target = user_moderation_env
    a_remote_user()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance'):
        response = client.post('/u/remote@other.example/block_instance',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true',
                                        'HX-Current-Url': 'https://other.example/some/page'})

    assert response.headers['HX-Redirect'] == '/home'


def test_deleting_your_own_account_runs_the_task_inline_in_debug(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)
    app.debug = True
    try:
        with patch('app.user.routes.send_deletion_requests') as requests:
            client.post('/delete_account',
                        data={'submit': 'Delete', 'csrf_token': token})
    finally:
        app.debug = False

    assert requests.call_args.args == (viewer.id,)
    assert requests.delay.call_args is None


def test_unblocking_a_community(app, user_moderation_env):
    from app.models import CommunityBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    db.session.add(CommunityBlock(user_id=viewer.id, community_id=community.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/user/community/{community.id}/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityBlock.query.count() == 0


def test_unblocking_a_community_that_is_not_blocked(app, user_moderation_env):
    from app.models import CommunityBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    db.session.add(CommunityBlock(user_id=target.id,
                                  community_id=community.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/user/community/{community.id}/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityBlock.query.count() == 1


def test_unblocking_an_unknown_community_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post('/user/community/9999/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 404


@pytest.mark.parametrize('current_url, expected', [
    ('https://test.piefed.local/user/settings',
     'https://test.piefed.local/user/settings'),
    ('https://test.piefed.local/c/general', '/home'),
])
def test_unblocking_a_community_from_htmx(app, user_moderation_env, current_url, expected):
    from app.models import CommunityBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    db.session.add(CommunityBlock(user_id=viewer.id, community_id=community.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/user/community/{community.id}/unblock',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': current_url})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == expected


def a_flair(community, name='Question'):
    """A flair of `community`."""
    from app.models import CommunityFlair

    flair = CommunityFlair(community_id=community.id, flair=name,
                           text_color='#000000', background_color='#ffffff')
    db.session.add(flair)
    db.session.commit()
    return flair


def test_unblocking_flair(app, user_moderation_env):
    from app.models import CommunityFlairBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    flair = a_flair(community)
    db.session.add(CommunityFlairBlock(user_id=viewer.id,
                                       community_id=community.id,
                                       community_flair_id=flair.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/user/flair/{flair.id}/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 302
    assert CommunityFlairBlock.query.count() == 0


def test_unblocking_flair_that_is_not_blocked(app, user_moderation_env):
    from app.models import CommunityFlairBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    flair = a_flair(community)
    db.session.add(CommunityFlairBlock(user_id=target.id,
                                       community_id=community.id,
                                       community_flair_id=flair.id))
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/user/flair/{flair.id}/unblock', data={'csrf_token': token})

    assert CommunityFlairBlock.query.count() == 1


def test_unblocking_unknown_flair_is_a_404(app, user_moderation_env):
    client, founder, viewer, target = user_moderation_env
    token = csrf(app, client)

    response = client.post('/user/flair/9999/unblock',
                           data={'csrf_token': token})

    assert response.status_code == 404


@pytest.mark.parametrize('current_url, expected', [
    ('https://test.piefed.local/user/settings',
     'https://test.piefed.local/user/settings'),
    ('https://test.piefed.local/c/general', '/home'),
])
def test_unblocking_flair_from_htmx(app, user_moderation_env, current_url, expected):
    from app.models import CommunityFlairBlock

    client, founder, viewer, target = user_moderation_env
    community = make_community('general')
    db.session.commit()
    flair = a_flair(community)
    db.session.add(CommunityFlairBlock(user_id=viewer.id,
                                       community_id=community.id,
                                       community_flair_id=flair.id))
    db.session.commit()
    token = csrf(app, client)

    response = client.post(f'/user/flair/{flair.id}/unblock',
                           data={'csrf_token': token},
                           headers={'HX-Request': 'true',
                                    'HX-Current-Url': current_url})

    assert response.status_code == 200
    assert response.headers['HX-Redirect'] == expected


def test_blocking_an_instance_from_another_profile_goes_home(app, user_moderation_env):
    """Any profile page sends the reader home: its author may be about to be hidden."""
    client, founder, viewer, target = user_moderation_env
    a_remote_user()
    token = csrf(app, client)

    with patch('app.user.routes.block_remote_instance'):
        response = client.post('/u/remote@other.example/block_instance',
                               data={'csrf_token': token},
                               headers={'HX-Request': 'true',
                                        'HX-Current-Url': 'https://test.piefed.local/u/target'})

    assert response.headers['HX-Redirect'] == '/home'


def test_a_banned_remote_account_cannot_be_reported(app, user_moderation_env):
    """Unlike a local one, a banned remote account may be found by the lookup, so the route's own check matters here."""
    client, founder, viewer, target = user_moderation_env
    remote = a_remote_user()
    remote.banned = True
    db.session.commit()
    token = csrf(app, client)

    with patch('app.user.routes.render_template', return_value='rendered'):
        response = client.post('/u/remote@other.example/report',
                               data=report_payload(token))

    assert response.status_code == 200
    assert Report.query.count() == 0


def test_unblocking_does_not_touch_somebody_elses_block(app, user_moderation_env):
    """The query must name the blocker as well as the person blocked."""
    client, founder, viewer, target = user_moderation_env
    db.session.add(UserBlock(blocker_id=founder.id, blocked_id=target.id))
    db.session.commit()
    token = csrf(app, client)

    client.post(f'/u/{target.user_name}/unblock', data={'csrf_token': token})

    remaining = UserBlock.query.one()
    assert remaining.blocker_id == founder.id


def test_the_deletion_task_never_federates_to_this_instance(app, user_moderation_env):
    """Instance 1 is this one, and its row may have an inbox. It is given one here, because without an inbox it would be
    skipped anyway.
    """
    from app.user.routes import send_deletion_requests

    client, founder, viewer, target = user_moderation_env
    local = Instance.query.filter_by(domain='test.piefed.local').one()
    local.inbox = 'https://test.piefed.local/inbox'
    other = make_instance('other.example', software='piefed')
    other.inbox = 'https://other.example/inbox'
    db.session.commit()

    with patch('app.user.routes.send_post_request') as send:
        with patch('app.models.Instance.online', return_value=True):
            send_deletion_requests(viewer.id)

    assert [call.args[0] for call in send.call_args_list] == [
        'https://other.example/inbox']
