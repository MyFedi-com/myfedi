"""The Redis users in app/utils.py: captchas and server-sent events, on `redis_double`, and the connection factory."""
import re

import redis

from app.utils import create_captcha, decode_captcha, get_redis_connection, publish_sse_event


class TestCreateCaptcha:
    """create_captcha, and that decode_captcha accepts its code."""

    def test_returns_an_image_an_audio_clip_and_a_uuid(self, app, redis_double):
        result = create_captcha()

        assert re.fullmatch(r'[0-9a-f]{24}', result['uuid'])
        assert result['image'].startswith('data:image/jpeg;base64,')
        assert result['audio'].startswith('data:audio/wav;base64,')

    def test_the_stored_code_is_accepted_by_decode_captcha(self, app, redis_double):
        result = create_captcha()
        stored = redis_double.get('captcha_' + result['uuid'])

        assert stored is not None
        assert decode_captcha(result['uuid'], stored) is True
        assert redis_double.get('captcha_' + result['uuid']) is None, \
            'a solved captcha must not be replayable'

    def test_the_requested_length_is_honoured(self, app, redis_double):
        """The code is read from Redis because `create_captcha` returns only the picture, the sound and the uuid."""
        result = create_captcha(length=6)
        assert len(redis_double.get('captcha_' + result['uuid'])) == 6

    def test_each_captcha_gets_its_own_uuid(self, app, redis_double):
        assert create_captcha()['uuid'] != create_captcha()['uuid']


class TestDecodeCaptcha:
    """Each captcha can be tried once: the key goes with the first attempt, right or wrong.
    tests/test_fixture_proofs.py covers case, reuse and malformed uuids. That two callers at once cannot both use a
    captcha rests on Redis's atomic GETDEL and has no test here.
    """

    def test_a_wrong_code_is_rejected(self, app, redis_double):
        redis_double.set('captcha_' + 'b' * 24, 'WXYZ')
        assert decode_captcha('b' * 24, 'nope') is False
        assert redis_double.get('captcha_' + 'b' * 24) is None, \
            'a failed attempt still consumes the key -- no retries'

    def test_an_unknown_uuid_is_rejected(self, app, redis_double):
        assert decode_captcha('c' * 24, 'wxyz') is False

    def test_a_none_uuid_is_rejected_without_raising(self, app, redis_double):
        assert decode_captcha(None, 'wxyz') is False

    def test_a_none_code_against_a_live_captcha_is_rejected_without_raising(self, app, redis_double):
        """WTForms leaves the field's data as None when the form omits it. The captcha must exist here, or the code
        would never be compared.
        """
        redis_double.set('captcha_' + 'd' * 24, 'WXYZ')
        assert decode_captcha('d' * 24, None) is False
        assert redis_double.get('captcha_' + 'd' * 24) is None, \
            'a None code still consumes the key -- no retries'


class TestGetRedisConnection:
    """get_redis_connection, for each form of connection string."""

    def test_a_tcp_connection_string_is_parsed(self, app):
        """No server is needed: `redis.Redis` connects only when a command is issued."""
        client = get_redis_connection('redis://localhost:6379/2')
        assert isinstance(client, redis.Redis)
        assert client.connection_pool.connection_kwargs['db'] == 2

    def test_a_unix_socket_connection_string_is_parsed(self, app):
        client = get_redis_connection('unix:///var/run/redis.sock?db=3')
        assert isinstance(client, redis.Redis)
        assert client.connection_pool.connection_kwargs['path'] == '/var/run/redis.sock'

    def test_no_argument_falls_back_to_configured_url(self, app):
        assert isinstance(get_redis_connection(), redis.Redis)


class TestPublishSseEvent:
    """publish_sse_event."""

    def test_publishes_to_the_named_channel(self, app, redis_double):
        pubsub = redis_double.pubsub()
        pubsub.subscribe('notifications:7')
        pubsub.get_message(timeout=1)          # the subscribe confirmation

        publish_sse_event('notifications:7', '{"num_notifs": 3}')

        message = pubsub.get_message(timeout=1)
        assert message['data'] == '{"num_notifs": 3}'
