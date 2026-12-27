"""`check_user_application`, which asks other instances whether they banned an applicant and warns the admins if any
did.

It hides the applicant's IP address and email among three invented ones, sends them to each server in
`ban_check_servers`, and sleeps in between. The tests take out the sleep, make `random.randint` return its lowest value,
which puts the real value first, and script the answers.

An error while asking a server is logged and swallowed. So a test that expects no warning also checks that the requests
were made: otherwise it would pass on a crash.

The task has a database connection of its own, so rows must be committed before it runs.
"""

from types import SimpleNamespace

import pytest

import app.shared.tasks.users as users_module
from app import db
from app.models import UserRegistration
from app.shared.tasks.users import check_user_application
from app.utils import set_setting
from tests.factories import make_instance, make_user, make_user_registration

APPLICANT_IP = '203.0.113.7'
APPLICANT_EMAIL = 'applicant@example.com'


def _seed(ip=APPLICANT_IP, email=APPLICANT_EMAIL):
    """A local user with an IP address and an email, and their application, all committed.

    Both matter: without an address the task skips the IP check, and a test that expects no warning could then pass for
    the wrong reason.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'applicant', local=True)
    user.ip_address = ip
    user.email = email
    db.session.commit()
    application = make_user_registration(user)
    return SimpleNamespace(instance=instance, user=user, application=application)


def _no_sleep(monkeypatch):
    """Take out the sleep of up to 30 seconds per server. The patch is on the users module, which imports the name."""
    monkeypatch.setattr('app.shared.tasks.users.sleep', lambda _seconds: None)


def _lowest_randint(monkeypatch):
    """Make `random.randint(a, b)` return `a`, which puts the real value first in both lists."""
    import random
    monkeypatch.setattr(random, 'randint', lambda a, _b: a)


class _Response:
    """A scripted answer that records that it was closed. An `httpx.Response` made by a mock may already count as
    closed.
    """

    def __init__(self, status_code, payload, closed):
        self.status_code = status_code
        self._payload = payload
        self._closed = closed

    def json(self):
        if isinstance(self._payload, _RaisingPayload):
            raise ValueError('simulated decode failure')
        return self._payload

    def close(self):
        self._closed.append(self)


class _RaisingPayload:
    """Marks an answer whose `json()` raises."""


_RAISING_PAYLOAD = _RaisingPayload()


def _recording_client(monkeypatch, *responses):
    """Replace `_capped_request` in the users module by one that hands out `responses`, pairs of status and payload, in
    order. A request too many is an error.

    The returned object has `posts` with address and data, `sends` with method, timeout and `keep_status`, and `closed`
    with the answers that were closed.
    """
    record = SimpleNamespace(posts=[], closed=[], sends=[])
    scripted = list(responses)

    def post(method, url, data=None, timeout=None, keep_status=False):
        record.posts.append((url, data))
        record.sends.append((method, timeout, keep_status))
        if not scripted:
            raise AssertionError(
                f'the double was scripted for {len(responses)} responses '
                f'and received request {len(record.posts)} to {url}')
        status_code, payload = scripted.pop(0)
        return _Response(status_code, payload, record.closed)

    monkeypatch.setattr('app.shared.tasks.users._capped_request', post)
    return record


def test_an_absent_application_returns_without_requests(db_session, monkeypatch):
    s = _seed()
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch)

    check_user_application(s.application.id + 1000)

    assert client.posts == []


def test_an_application_without_a_user_returns_without_requests(
        db_session, monkeypatch):
    """An application without a user would fail in the loop, where the error is logged and swallowed. So the log is
    checked too: it shows that the loop was never entered.
    """
    import app.shared.tasks.users as users_module

    s = _seed()
    s.application.user_id = None
    db.session.commit()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch)
    errors = []
    monkeypatch.setattr(users_module.current_app.logger, 'error',
                         lambda msg: errors.append(msg))

    check_user_application(s.application.id)

    assert client.posts == []
    assert errors == []


def test_no_ban_check_servers_configured_makes_no_requests(
        db_session, monkeypatch):
    s = _seed()
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch)

    check_user_application(s.application.id)

    assert client.posts == []


def test_the_seed_supplies_an_ip_address(db_session):
    """Checks the seed, because other tests could pass for the wrong reason without these values."""
    s = _seed()

    assert s.user.ip_address == APPLICANT_IP
    assert s.user.email == APPLICANT_EMAIL


def test_each_leg_is_a_capped_post_keeping_its_status(db_session, monkeypatch):
    """Another server controls the answer, so its size and time must be limited."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, [False]))

    check_user_application(s.application.id)

    assert client.sends == [('POST', 5, True), ('POST', 5, True)]


def test_an_endless_answer_is_cut_off_and_counts_nothing(db_session, monkeypatch, http_mock):
    """The real request with an answer that never ends. It must not hang the task, and it counts as no answer."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    route = http_mock.post('https://real.example/api/is_ip_banned').respond(
        200, content=(b'[true, ' * 10000 for _ in iter(int, 1)))

    check_user_application(s.application.id)

    assert route.call_count == 1
    assert route.calls[0].request.extensions['timeout']['read'] == 5
    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None


def test_a_blank_line_in_the_setting_is_skipped(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', '\n   \nreal.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, [False]))

    check_user_application(s.application.id)

    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_the_real_ip_is_hidden_among_three_fakes(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, [False]))

    check_user_application(s.application.id)

    _url, data = client.posts[0]
    submitted = data['ip_addresses'].split(',')
    assert len(submitted) == 4
    assert submitted[0] == APPLICANT_IP


def test_a_banned_ip_at_the_real_index_counts(db_session, monkeypatch):
    """The email check says no, so the count can only come from the IP check."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    _recording_client(monkeypatch, (200, [True]), (200, [False]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning == '1 instances have banned this account.'


def test_a_non_200_ip_response_counts_nothing(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (500, None), (200, [False]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_an_empty_ip_result_list_counts_nothing(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, []), (200, [False]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_a_false_result_at_the_real_index_counts_nothing(db_session, monkeypatch):
    """The answers for the invented addresses must not count."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(
        monkeypatch, (200, [False, True, True, True]), (200, [False]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_the_real_email_is_hidden_among_three_fakes(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, [False]))

    check_user_application(s.application.id)

    _url, data = client.posts[1]
    submitted = data['emails'].split(',')
    assert len(submitted) == 4
    assert submitted[0] == APPLICANT_EMAIL


def test_a_banned_email_counts(db_session, monkeypatch):
    """The IP check says no, so the count can only come from the email check."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    _recording_client(monkeypatch, (200, [False]), (200, [True]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning == '1 instances have banned this account.'


def test_a_non_200_email_response_counts_nothing(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (500, None))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_an_empty_email_result_list_counts_nothing(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, []))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_a_false_result_at_the_real_email_index_counts_nothing(
        db_session, monkeypatch):
    """The answers for the invented addresses must not count."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(
        monkeypatch, (200, [False]), (200, [False, True, True, True]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning is None
    assert [url for url, _data in client.posts] == [
        'https://real.example/api/is_ip_banned',
        'https://real.example/api/is_email_banned',
    ]


def test_both_legs_banned_counts_one_instance(db_session, monkeypatch):
    """The warning counts instances, not checks."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    _recording_client(monkeypatch, (200, [True]), (200, [True]))

    check_user_application(s.application.id)

    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning == '1 instances have banned this account.'


def test_a_failing_domain_does_not_stop_the_next_one(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'broken.example\nworking.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(
        monkeypatch,
        (200, _RAISING_PAYLOAD),   # broken.example IP leg: json() raises
        (200, [False]),            # working.example IP leg
        (200, [False]),            # working.example email leg
    )

    check_user_application(s.application.id)

    assert [url for url, _data in client.posts] == [
        'https://broken.example/api/is_ip_banned',
        'https://working.example/api/is_ip_banned',
        'https://working.example/api/is_email_banned',
    ]


def test_the_warning_update_binds_its_parameters(db_session, monkeypatch):
    """The column is read back, because the call alone would not show that the update worked."""
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    _recording_client(monkeypatch, (200, [True]), (200, [True]))

    check_user_application(s.application.id)

    db.session.expire_all()
    persisted = db.session.get(UserRegistration, s.application.id)
    assert persisted.warning == '1 instances have banned this account.'


def test_both_responses_are_closed(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [False]), (200, [False]))

    check_user_application(s.application.id)

    assert len(client.closed) == 2


def test_a_response_whose_json_raises_is_still_closed(db_session, monkeypatch):
    s = _seed()
    set_setting('ban_check_servers', 'broken.example\nworking.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(
        monkeypatch,
        (200, _RAISING_PAYLOAD),   # broken.example IP leg: json() raises
        (200, [False]),            # working.example IP leg
        (200, [False]),            # working.example email leg
    )

    check_user_application(s.application.id)

    assert len(client.closed) == 3


def test_a_database_failure_rolls_back_and_re_raises(db_session, monkeypatch):
    """The session fails on its first statement, so no server needs to be set up. The patch is on the users module,
    which imports the name.
    """
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.users as users_module

    s = _seed()

    calls = []

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            calls.append('rollback')
            return real_rollback()

        def close():
            calls.append('close')
            return real_close()

        def execute(*_args, **_kwargs):
            raise RuntimeError('database refused the update')

        session.rollback = rollback
        session.close = close
        session.execute = execute
        return session

    monkeypatch.setattr(users_module, 'get_task_session', _make)

    with pytest.raises(RuntimeError):
        check_user_application(s.application.id)

    assert calls == ['rollback', 'close']


def test_the_session_is_closed_on_the_happy_path(db_session, monkeypatch):
    """Without this, a session closed only after an error would pass."""
    from app import db as _db
    from sqlalchemy.orm import Session as _Session
    import app.shared.tasks.users as users_module

    s = _seed()
    set_setting('ban_check_servers', 'real.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    _recording_client(monkeypatch, (200, [False]), (200, [False]))

    calls = []

    def _make():
        session = _Session(bind=_db.engine)
        real_rollback, real_close = session.rollback, session.close

        def rollback():
            calls.append('rollback')
            return real_rollback()

        def close():
            calls.append('close')
            return real_close()

        session.rollback = rollback
        session.close = close
        return session

    monkeypatch.setattr(users_module, 'get_task_session', _make)

    check_user_application(s.application.id)

    assert calls == ['close']


@pytest.mark.parametrize('ip', [None, ''])
def test_an_applicant_with_no_ip_still_gets_the_email_check(db_session, monkeypatch, ip):
    """An account registered over the onion service has no IP address. The email check must still run, without an error
    in the log.
    """
    s = _seed(ip=ip)
    set_setting('ban_check_servers', 'one.example\ntwo.example')
    _no_sleep(monkeypatch)
    _lowest_randint(monkeypatch)
    client = _recording_client(monkeypatch, (200, [True]), (200, [False]))
    errors = []
    monkeypatch.setattr(users_module.current_app.logger, 'error', lambda msg: errors.append(msg))

    check_user_application(s.application.id)

    assert [url for url, _ in client.posts] == ['https://one.example/api/is_email_banned',
                                                'https://two.example/api/is_email_banned']
    assert all(APPLICANT_EMAIL in data['emails'].split(',') for _, data in client.posts)
    assert errors == []
    db.session.expire_all()
    assert db.session.get(UserRegistration, s.application.id).warning == '1 instances have banned this account.'
