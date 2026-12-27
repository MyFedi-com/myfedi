"""app/api/alpha/utils/admin.py, the admin API's registration queue, and shared_error_handler in
app/api/alpha/__init__.py, which turns its failures into responses.
get_registration_list shows every applicant's email address and answer, and put_registration_approve deletes the
account when it denies, so a refusal is asserted on what it left undone as well as on its message.
"""
import pytest
from unittest.mock import MagicMock, patch

from flask_limiter import RateLimitExceeded
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.api.alpha.utils.admin import get_registration_list, put_registration_approve
from app.models import ModLog, Notification, User, UserRegistration
from tests.factories import (bearer, grant_permission, make_user_registration,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')


def _approver(user):
    """Let `user` approve registrations. Not for `api_baseline.user1`: id 1 passes every permission check, so it could
    not show which permission is enforced."""
    grant_permission(user, 'approve registrations')
    return user


def _permitted_approver(instance, name='approver'):
    """An approver who is not user 1 and holds only 'approve registrations', so that a guard naming another permission
    would refuse them."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    grant_permission(user, 'approve registrations')
    return user


def _nobody(instance, name='ordinary'):
    """A user with no permissions. `api_baseline.user1` will not do: id 1 has every permission, whatever its roles."""
    user = make_user(instance, name, local=True)
    user.verified = True
    db.session.commit()
    assert user.id != 1
    return user


def _applicant(instance, name='hopeful', answer='because I like it here',
               verified=True):
    user = make_user(instance, name, local=True)
    user.verified = verified
    user.email = f'{name}@example.com'
    db.session.commit()
    registration = make_user_registration(user, answer=answer, status=0)
    return user, registration


def test_an_approver_can_read_the_pending_applications(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)

    with app.test_request_context('/'):
        result = get_registration_list(bearer(admin), {})

    assert [r['user_id'] for r in result['registrations']] == [applicant.id]
    assert result['registrations'][0]['answer'] == 'because I like it here'


def test_a_user_without_the_permission_cannot_read_them(app, db_session, api_baseline):
    """Asserted by the exception, because an empty list would also satisfy a handler that ran the query first."""
    instance = api_baseline.instance_local
    ordinary = _nobody(instance)
    _applicant(instance)

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='Insufficient permissions'):
            get_registration_list(bearer(ordinary), {})


def test_an_unauthenticated_caller_cannot_read_them(app, db_session, api_baseline):
    """The token is checked before the permission, so the refusal has another message."""
    instance = api_baseline.instance_local
    _applicant(instance)

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='incorrect_login'):
            get_registration_list('Bearer not-a-real-token', {})


def test_only_pending_applications_are_listed_by_default(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    pending, _ = _applicant(instance, name='pending')
    done, done_registration = _applicant(instance, name='done')
    done_registration.status = 1
    db.session.commit()

    with app.test_request_context('/'):
        result = get_registration_list(bearer(admin), {})

    assert [r['user_id'] for r in result['registrations']] == [pending.id]


def test_every_application_can_be_asked_for(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    pending, _ = _applicant(instance, name='pending')
    done, done_registration = _applicant(instance, name='done')
    done_registration.status = 1
    db.session.commit()

    with app.test_request_context('/'):
        result = get_registration_list(bearer(admin), {'pending_only': False})

    assert {r['user_id'] for r in result['registrations']} == {pending.id, done.id}


@pytest.mark.parametrize('pending_only, sort, oldest_first', [
    (True, 'New', False),
    (True, 'Old', True),
    (False, 'New', False),
    (False, 'Old', True),
])
def test_the_applications_can_be_sorted_either_way(app, db_session, api_baseline,
                                                   pending_only, sort, oldest_first):
    from datetime import timedelta
    from app.models import utcnow

    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    first, first_registration = _applicant(instance, name='early')
    second, second_registration = _applicant(instance, name='late')
    first_registration.created_at = utcnow() - timedelta(days=2)
    second_registration.created_at = utcnow()
    db.session.commit()

    with app.test_request_context('/'):
        result = get_registration_list(bearer(admin),
                                       {'pending_only': pending_only, 'sort': sort})

    ids = [r['user_id'] for r in result['registrations']]
    assert ids == ([first.id, second.id] if oldest_first else [second.id, first.id])


def test_the_listing_is_paginated(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    for index in range(3):
        _applicant(instance, name=f'hopeful{index}')

    with app.test_request_context('/'):
        page_one = get_registration_list(bearer(admin), {'limit': 2, 'page': 1})
        page_two = get_registration_list(bearer(admin), {'limit': 2, 'page': 2})

    assert len(page_one['registrations']) == 2
    assert len(page_two['registrations']) == 1


def test_a_user_without_the_permission_cannot_approve(app, db_session, api_baseline):
    """The status is asserted too, because a handler that refused after acting would also raise."""
    instance = api_baseline.instance_local
    ordinary = _nobody(instance)
    applicant, registration = _applicant(instance)

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='Insufficient permissions'):
            put_registration_approve(bearer(ordinary),
                                     {'user_id': applicant.id, 'approve': True})

    db.session.expire_all()
    assert UserRegistration.query.filter_by(user_id=applicant.id).first().status == 0


def test_a_user_without_the_permission_cannot_deny(app, db_session, api_baseline):
    """Denial deletes the account, so the applicant must still exist."""
    instance = api_baseline.instance_local
    ordinary = _nobody(instance)
    applicant, registration = _applicant(instance)
    applicant_id = applicant.id

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='Insufficient permissions'):
            put_registration_approve(bearer(ordinary),
                                     {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert db.session.get(User, applicant_id) is not None


def test_an_unauthenticated_caller_cannot_approve(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    applicant, registration = _applicant(instance)

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='incorrect_login'):
            put_registration_approve('Bearer not-a-real-token',
                                     {'user_id': applicant.id, 'approve': True})

    db.session.expire_all()
    assert UserRegistration.query.filter_by(user_id=applicant.id).first().status == 0


def test_approving_an_application_records_who_approved_it(app, db_session,
                                                          api_baseline):
    """`approved_by` on the row says which admin let the account in."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)

    with app.test_request_context('/'):
        with patch('app.shared.registration.finalize_user_setup'):
            with patch('app.shared.registration.send_registration_approved_email'):
                put_registration_approve(bearer(admin),
                                         {'user_id': applicant.id, 'approve': True})

    db.session.expire_all()
    stored = UserRegistration.query.filter_by(user_id=applicant.id).first()
    assert stored.status == 1
    assert stored.approved_by == admin.id
    assert stored.approved_at is not None


def test_approving_a_verified_applicant_finishes_their_setup(app, db_session,
                                                             api_baseline):
    """Both calls are patched, because finalize_user_setup writes keys and the email sender reaches SMTP."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance, verified=True)

    with app.test_request_context('/'):
        with patch('app.shared.registration.finalize_user_setup') as finalize:
            with patch('app.shared.registration.send_registration_approved_email') as email:
                put_registration_approve(bearer(admin),
                                         {'user_id': applicant.id, 'approve': True})

    assert finalize.call_args.args[0].id == applicant.id
    assert email.call_args.args[0].id == applicant.id


def test_approving_an_unverified_applicant_does_not_finish_their_setup(app, db_session,
                                                                        api_baseline):
    """An applicant who has not confirmed their email address is approved but not set up."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance, verified=False)

    with app.test_request_context('/'):
        with patch('app.shared.registration.finalize_user_setup') as finalize:
            with patch('app.shared.registration.send_registration_approved_email') as email:
                put_registration_approve(bearer(admin),
                                         {'user_id': applicant.id, 'approve': True})

    assert finalize.call_args_list == []
    assert email.call_args_list == []

    db.session.expire_all()
    assert UserRegistration.query.filter_by(user_id=applicant.id).first().status == 1


def test_denying_an_application_removes_the_account(app, db_session, api_baseline):
    """It exists so that a rejected username becomes available again."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)
    applicant_id, registration_id = applicant.id, registration.id

    with app.test_request_context('/'):
        put_registration_approve(bearer(admin),
                                 {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert db.session.get(User, applicant_id) is None
    assert db.session.get(UserRegistration, registration_id) is None


def test_denying_an_application_clears_the_notifications_it_caused(app, db_session,
                                                                    api_baseline):
    """The signup notifies every admin; each recipient's unread counter must drop with the notification."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)
    admin.unread_notifications = 1
    db.session.add(Notification(user_id=admin.id, author_id=applicant.id,
                                title='New registration', url='/admin/registrations',
                                read=False))
    db.session.commit()
    applicant_id = applicant.id

    with app.test_request_context('/'):
        put_registration_approve(bearer(admin),
                                 {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert Notification.query.filter_by(author_id=applicant_id).count() == 0
    assert db.session.get(User, admin.id).unread_notifications == 0


def test_a_notification_already_read_does_not_change_the_counter(app, db_session,
                                                                  api_baseline):
    """A read notification goes too, but the counter must not drop for it or the badge would go negative."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)
    admin.unread_notifications = 0
    db.session.add(Notification(user_id=admin.id, author_id=applicant.id,
                                title='New registration', url='/admin/registrations',
                                read=True))
    db.session.commit()
    applicant_id = applicant.id

    with app.test_request_context('/'):
        put_registration_approve(bearer(admin),
                                 {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert Notification.query.filter_by(author_id=applicant_id).count() == 0
    assert db.session.get(User, admin.id).unread_notifications == 0


def test_an_application_that_is_not_pending_cannot_be_acted_on(app, db_session,
                                                               api_baseline):
    """Only pending rows are found, so an approved account cannot be deleted by sending the denial again."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)
    registration.status = 1
    db.session.commit()
    applicant_id = applicant.id

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='Problem finding registration'):
            put_registration_approve(bearer(admin),
                                     {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert db.session.get(User, applicant_id) is not None


def test_a_user_id_with_no_application_is_refused(app, db_session, api_baseline):
    """Or the endpoint would delete any account for anyone who holds the permission."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    bystander = make_user(instance, 'bystander', local=True)
    db.session.commit()
    bystander_id = bystander.id

    with app.test_request_context('/'):
        with pytest.raises(Exception, match='Problem finding registration'):
            put_registration_approve(bearer(admin),
                                     {'user_id': bystander_id, 'approve': False})

    db.session.expire_all()
    assert db.session.get(User, bystander_id) is not None


def _handle(app, exception):
    from app.api.alpha import shared_error_handler

    with app.test_request_context('/api/alpha/site'):
        response, status = shared_error_handler(exception)
        return response.get_json(), status


def test_a_rate_limited_caller_is_told_to_slow_down(app, db_session):
    """A client needs a 429 in order to back off."""
    body, status = _handle(app, RateLimitExceeded(type('Limit', (), {
        'limit': '1 per second', 'error_message': None, 'scope': None, 'key': 'k'})()))

    assert status == 429
    assert body['code'] == 429


def test_a_missing_row_is_reported_as_not_found(app, db_session):
    body, status = _handle(app, NoResultFound('no such row'))

    assert status == 400
    assert body['status'] == 'Not found'


def test_a_blocking_io_error_is_reported_as_bad_credentials(app, db_session):
    """The API's password check raises BlockingIOError for a wrong password."""
    body, status = _handle(app, BlockingIOError('bind failed'))

    assert status == 400
    assert body['status'] == 'Bad credentials'


def test_a_validation_failure_reports_the_fields_that_failed(app, db_session):
    from werkzeug.exceptions import UnprocessableEntity

    error = UnprocessableEntity()
    error.data = {'messages': {'json': {'name': ['Missing data for required field.']}}}

    body, status = _handle(app, error)

    assert status == 400
    assert body['message'] == 'Validation failed'
    assert body['status'] == {'json': {'name': ['Missing data for required field.']}}


def test_an_authorization_refusal_reaches_the_caller_as_its_message(app, db_session):
    """A refusal is a plain Exception, so it answers 400 and not 403: the message is all that tells it from a malformed
    request."""
    body, status = _handle(app, Exception('Insufficient permissions to manage registrations'))

    assert status == 400
    assert body['status'] == 'Bad Request'
    assert body['message'] == 'Insufficient permissions to manage registrations'


def test_an_internal_failures_text_is_not_echoed_to_the_caller(app, db_session):
    """An internal error's text may name a table, a column or a path, so only the application's own refusals keep
    theirs."""
    body, status = _handle(app, RuntimeError('relation "user_role" does not exist'))

    assert status == 500
    assert body['message'] == 'internal error'


@pytest.mark.parametrize('error, info, stack_trace', [
    (Exception('incorrect_login'), False, False),
    (Exception('No object found.'), False, False),
    (Exception('access_denied'), True, False),
    (RuntimeError('something genuinely broke'), False, True),
])
def test_only_unexpected_failures_are_logged(app, db_session, error, info, stack_trace):
    """Two routine refusals are not logged at all, other refusals are logged at info, and only an internal error gets a
    stack trace."""
    from app.api.alpha import shared_error_handler

    with app.test_request_context('/api/alpha/site'):
        with patch('app.api.alpha.current_app', new_callable=MagicMock) as current_app_mock:
            current_app_mock.config = {'SENTRY_DSN': None}
            shared_error_handler(error)

            assert bool(current_app_mock.logger.info.call_args_list) is info
            assert bool(current_app_mock.logger.exception.call_args_list) is stack_trace


@pytest.mark.parametrize('dsn, captured', [
    ('https://public@sentry.example/1', True),
    (None, False),
])
def test_sentry_is_told_only_when_it_is_configured(app, db_session, dsn, captured):
    from app.api.alpha import shared_error_handler

    with app.test_request_context('/api/alpha/site'):
        with patch('app.api.alpha.sentry_sdk') as sentry:
            with patch('app.api.alpha.current_app', new_callable=MagicMock) as current_app_mock:
                current_app_mock.config = {'SENTRY_DSN': dsn}
                shared_error_handler(RuntimeError('something genuinely broke'))

            assert bool(sentry.capture_exception.call_args_list) is captured


def test_a_request_validation_failure_is_not_sent_to_sentry(app, db_session):
    """A request that fails its schema is the caller's mistake."""
    from werkzeug.exceptions import UnprocessableEntity

    from app.api.alpha import shared_error_handler

    error = UnprocessableEntity()
    error.data = {'messages': {'json': {'name': ['Missing data.']}}}

    with app.test_request_context('/api/alpha/site'):
        with patch('app.api.alpha.sentry_sdk') as sentry:
            with patch('app.api.alpha.current_app', new_callable=MagicMock) as current_app_mock:
                current_app_mock.config = {'SENTRY_DSN': 'https://public@sentry.example/1'}
                shared_error_handler(error)

            sentry.capture_exception.assert_not_called()


def test_the_founding_account_passes_every_permission_check(app, db_session,
                                                            api_baseline):
    """The first account can always administer the site, so an authorization test that uses it as the unprivileged party
    proves nothing."""
    from app.utils import user_access

    founder = api_baseline.user1

    assert founder.id == 1
    # .count(), because User.roles is a dynamic relationship: the attribute is a query and never equals a list.
    assert founder.roles.count() == 0
    assert user_access('approve registrations', founder.id) is True
    assert user_access('a permission that does not exist', founder.id) is True
    assert user_access('approve registrations', 0) is False


def test_the_newest_application_is_listed_first_by_default(app, db_session,
                                                           api_baseline):
    """`sort` defaults to "New"; the tests above pass it."""
    from datetime import timedelta
    from app.models import utcnow

    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    first, first_registration = _applicant(instance, name='early')
    second, second_registration = _applicant(instance, name='late')
    first_registration.created_at = utcnow() - timedelta(days=2)
    second_registration.created_at = utcnow()
    db.session.commit()

    with app.test_request_context('/'):
        result = get_registration_list(bearer(admin), {})

    assert [r['user_id'] for r in result['registrations']] == [second.id, first.id]


def test_the_denial_path_deletes_the_registration_twice_over(app, db_session,
                                                             api_baseline):
    """delete_dependencies removes the registration and never reads the `deleted` flag, so neither deny_registration's
    own delete of the row nor its setting of the flag can be seen from outside."""
    import inspect

    from app.models import User as UserModel

    source = inspect.getsource(UserModel.delete_dependencies)
    assert 'UserRegistration' in source
    assert 'self.deleted' not in source

    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, registration = _applicant(instance)
    applicant_id, registration_id = applicant.id, registration.id

    with app.test_request_context('/'):
        put_registration_approve(bearer(admin),
                                 {'user_id': applicant_id, 'approve': False})

    db.session.expire_all()
    assert db.session.get(UserRegistration, registration_id) is None
    assert db.session.get(User, applicant_id) is None


def test_an_api_approval_is_in_the_modlog_as_the_queue_writes_it(app, db_session, api_baseline):
    """The API calls the queue's own function."""
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, _registration = _applicant(instance)

    with app.test_request_context('/'):
        with patch('app.shared.registration.finalize_user_setup'), patch('app.shared.registration.send_registration_approved_email'):
            put_registration_approve(bearer(admin), {'user_id': applicant.id, 'approve': True})

    (entry,) = ModLog.query.filter_by(action='approve_registration').all()
    assert entry.user_id == admin.id and entry.target_user_id == applicant.id


def test_an_api_denial_is_in_the_modlog_as_the_queue_writes_it(app, db_session, api_baseline):
    instance = api_baseline.instance_local
    admin = _permitted_approver(instance)
    applicant, _registration = _applicant(instance, name='turnedaway')

    with app.test_request_context('/'):
        put_registration_approve(bearer(admin), {'user_id': applicant.id, 'approve': False})

    (entry,) = ModLog.query.filter_by(action='deny_registration').all()
    assert entry.user_id == admin.id and entry.link_text == 'turnedaway'
