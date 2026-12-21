"""When the origin of an object answers 200 with something that is not JSON, the reason in the incoming-activity log
says which address was asked and what came back, so an operator can tell a bot check from a post that is gone."""
import pytest

from app.activitypub.util import APLOG_ANNOUNCE, APLOG_FAILURE, log_incoming_ap
from app.activitypub.fetch import fetch_object_capped
from app.models import ActivityPubLog

URI = 'https://peer.example/post/1'
PREFIX = f'the object response was not JSON: {URI} answered with '


def _reason(http_mock, body, uri=URI):
    http_mock.get(uri).respond(200, content=body)
    document, reason = fetch_object_capped(uri)
    assert document is None
    return reason


@pytest.mark.parametrize('body, answer', [
    (b'<!DOCTYPE html><html><head><title>Just a\n moment...</title>', 'a web page titled "Just a moment..."'),
    (b'\n <HTML><TITLE lang="en">Gone</TITLE>', 'a web page titled "Gone"'),
    (b'\xef\xbb\xbf<html><title>Gone</title>', 'a web page titled "Gone"'),   # a byte order mark first
    (b'<html><body>no title</body></html>', 'a web page without a title'),
    (b'<html><title> </title>', 'a web page without a title'),
    (b'', 'an empty body'),
    (b' \n', 'an empty body'),
    (b'not json', '8 bytes of something else'),
])
def test_the_reason_names_the_address_and_the_answer(app, db_session, http_mock, body, answer):
    assert _reason(http_mock, body) == PREFIX + answer


def test_a_long_title_and_a_long_address_are_cut(app, db_session, http_mock):
    uri = 'https://peer.example/' + 'a' * 3000

    reason = _reason(http_mock, b'<html><title>' + b't' * 5000 + b'</title>', uri)

    assert uri[:500] in reason and uri[:501] not in reason
    assert reason.endswith('a web page titled "' + 't' * 100 + '"')


def test_a_title_the_database_would_refuse_is_still_logged(app, db_session, http_mock, monkeypatch):
    """PostgreSQL text holds no NUL, and a title is the peer's to choose."""
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    reason = _reason(http_mock, b'<html><title>a\x00b\xff\x1b[31m</title>')

    log_incoming_ap('https://peer.example/activities/1', APLOG_ANNOUNCE, APLOG_FAILURE, None, reason)

    assert ActivityPubLog.query.one().exception_message == PREFIX + 'a web page titled "ab�[31m"'
