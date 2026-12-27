"""Shared fixtures (`redis_double`, `s3_bucket`, the inline Celery) proved, where possible by driving real application
code through them. A test that fakeredis stores what you put in it would only test fakeredis.
"""

import boto3
import pytest

from app.instance.util import bulk_follow
from app.models import ActivityPubLog, UserFollower
from app.utils import decode_captcha
from tests.factories import make_instance, make_site, make_user


def test_redis_double_backs_a_real_captcha_round_trip(app, redis_double):
    """decode_captcha reads back what generate stored, through the double."""
    uuid = 'a' * 24
    redis_double.set('captcha_' + uuid, 'WXYZ', ex=1800)

    assert decode_captcha(uuid, 'wxyz') is True, 'comparison is case-insensitive'
    assert decode_captcha(uuid, 'wxyz') is False, 'the code is consumed on use'


def test_redis_double_rejects_a_malformed_uuid(app, redis_double):
    """The key and its code are seeded, so a decode_captcha without its guard would return True here. decode_captcha
    deletes a key it reads, so the surviving key shows that Redis was never asked.
    """
    redis_double.set('captcha_not-a-uuid', 'WXYZ', ex=1800)

    assert decode_captcha('not-a-uuid', 'wxyz') is False, \
        'the guard must reject before the seeded code can match'
    assert redis_double.get('captcha_not-a-uuid') == 'WXYZ', \
        'the key survives, so no Redis lookup happened'


def test_s3_bucket_fixture_provides_a_usable_bucket(app, s3_bucket):
    """The bucket exists and is empty, so a test can assert on what code puts in it."""
    client = boto3.client('s3')
    listing = client.list_objects_v2(Bucket=s3_bucket)

    assert listing['ResponseMetadata']['HTTPStatusCode'] == 200
    assert listing.get('KeyCount', 0) == 0


def test_delay_runs_the_task_inline(app, db_session, federation_peer):
    """task_always_eager, proved by effect: without it .delay() would queue the task and leave no row."""
    make_instance('test.piefed.local', software='piefed')
    make_site()
    local = make_user(None, 'localuser', local=True)
    federation_peer('wakko@mastodon.example')

    bulk_follow.delay(local.id, ['wakko@mastodon.example'])

    assert UserFollower.query.filter_by(local_user_id=local.id,
                                        is_inward=False).count() == 1


def test_delay_reraises_a_failing_task(app, db_session, federation_peer):
    """task_eager_propagates: without it .delay() returns normally, and a broken task looks like a passing one."""
    make_instance('test.piefed.local', software='piefed')
    make_site()

    with pytest.raises(Exception):
        bulk_follow.delay(999999, ['wakko@mastodon.example'])


def test_delivery_can_be_proved_when_the_sender_has_keys(app, db_session, federation_peer):
    """The recipe tests/README.md gives for asserting that an activity was delivered. It needs include_inbox=True, so
    that there is a route to match, and a sender with a key pair, as signing needs the private key.
    """
    make_instance('test.piefed.local', software='piefed')
    make_site()
    local = make_user(None, 'localuser', local=True, with_keys=True)
    federation_peer('wakko@mastodon.example', include_inbox=True)

    bulk_follow.delay(local.id, ['wakko@mastodon.example'])

    log = ActivityPubLog.query.filter_by(activity_type='Follow').one()
    assert log.result == 'success', log.exception_message
