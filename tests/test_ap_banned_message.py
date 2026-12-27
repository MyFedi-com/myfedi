"""`process_banned_message`: recording that a peer has banned one of our users.

post_request calls it when a delivery comes back 400 with `person_is_banned_from_site` in the body. Status
and body are the peer's choice, so both are untrusted. The phrase is only looked for as text, so the body
need not be JSON.

A ban is recorded against the host we delivered to, so a peer can only speak for itself.
"""
import pytest
from flask import g
from unittest.mock import patch

from app import db
from app.activitypub.signature import process_banned_message
from app.models import Instance, Site
from tests.factories import make_instance, make_user

PEER = 'peer.banned.test'


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    db.session.commit()
    instance = make_instance(PEER)
    user = make_user(instance, 'alice')
    user.ap_profile_id = f'https://{PEER}/u/alice'
    user.ap_public_url = f'https://{PEER}/u/alice'
    db.session.commit()
    return instance, user


def bans():
    return db.session.execute(
        db.text('SELECT count(*) FROM instance_ban')).scalar()


def ban_rows():
    return db.session.execute(db.text(
        'SELECT user_id, instance_id, banned_until FROM instance_ban')).all()


UNUSABLE = [{}, {'msg': 'x'}, {'message': None}, {'message': 5},
            {'message': []}, {'message': {}}, {'message': True},
            {'message': ''}, {'message': '   '}]


class TestABodyThatNamesNobody:
    @pytest.mark.parametrize('body', UNUSABLE)
    def test_it_bans_nobody(self, app, env, body):
        process_banned_message(body, PEER, db.session)

        assert bans() == 0

    @pytest.mark.parametrize('body', [None, [], 'a string', 5])
    def test_a_body_that_is_not_an_object(self, app, env, body):
        """`result.json()` returns whatever parses: a list, a string or a number."""
        process_banned_message(body, PEER, db.session)

        assert bans() == 0

    def test_an_unresolvable_actor_bans_nobody(self, app, env):
        """Being named by a peer must not fetch or create the actor."""
        process_banned_message({'message': f'https://{PEER}/u/nobody'}, PEER,
                               db.session)

        assert bans() == 0


class TestABodyThatNamesSomeone:
    def test_the_ban_is_recorded(self, app, env):
        instance, user = env

        process_banned_message({'message': f'https://{PEER}/u/alice'}, PEER,
                               db.session)

        rows = ban_rows()
        assert len(rows) == 1
        assert rows[0][0] == user.id and rows[0][1] == instance.id

    def test_the_ban_lasts_a_day(self, app, env):
        """A refusal is tried again tomorrow; without an expiry one 400 would be final."""
        from app.models import utcnow

        before = utcnow()
        process_banned_message({'message': f'https://{PEER}/u/alice'}, PEER,
                               db.session)

        banned_until = ban_rows()[0][2]
        assert 0 < (banned_until - before).total_seconds() <= 86400 + 60

    def test_a_padded_actor_id_still_resolves(self, app, env):
        process_banned_message({'message': f'  https://{PEER}/u/alice  '}, PEER,
                               db.session)

        assert bans() == 1

    def test_a_second_message_updates_rather_than_duplicates(self, app, env):
        """A peer that refuses every delivery must not add a row per attempt."""
        process_banned_message({'message': f'https://{PEER}/u/alice'}, PEER,
                               db.session)
        first = ban_rows()[0][2]
        process_banned_message({'message': f'https://{PEER}/u/alice'}, PEER,
                               db.session)

        rows = ban_rows()
        assert len(rows) == 1
        assert rows[0][2] >= first

    def test_a_domain_this_instance_does_not_know_bans_nobody(self, app, env):
        """The domain comes from the inbox url, and may match no Instance."""
        process_banned_message({'message': f'https://{PEER}/u/alice'},
                               'nosuch.test', db.session)

        assert bans() == 0

    def test_the_domain_is_matched_case_insensitively(self, app, env):
        """The inbox url keeps the case the peer published."""
        instance, user = env

        process_banned_message({'message': f'https://{PEER}/u/alice'},
                               PEER.upper(), db.session)

        assert bans() == 1


class TestTheCallerSide:
    """The same through `post_request`, with the doubles of tests/test_activitypub_signature.py.

    `result.close()` comes after this branch, so an exception in it would leak the response; `_Response`
    records the close.
    """

    BANNED = 'person_is_banned_from_site'

    def _deliver_400(self, payload=None, raises=None, text=None):
        from tests.test_activitypub_signature import _Response, _deliver

        response = _Response(status_code=400,
                             text=text if text is not None else self.BANNED,
                             payload=payload)
        if raises is not None:
            def boom():
                raise raises
            response.json = boom
        _deliver(response, uri=f'https://{PEER}/inbox')
        return response

    def test_a_body_that_is_not_json_does_not_leak_the_response(self, app, env):
        """An HTML error page can carry the phrase."""
        import json

        response = self._deliver_400(raises=json.JSONDecodeError('no', '', 0),
                                     text=f'<html>{self.BANNED}</html>')

        assert response.closed is True
        assert bans() == 0

    def test_a_json_body_naming_nobody_does_not_leak_the_response(self, app, env):
        response = self._deliver_400(payload={})

        assert response.closed is True
        assert bans() == 0

    @pytest.mark.parametrize('payload', [{'message': None}, {'message': 5},
                                         {'message': []}])
    def test_an_unusable_actor_does_not_leak_the_response(self, app, env,
                                                          payload):
        response = self._deliver_400(payload=payload)

        assert response.closed is True
        assert bans() == 0

    def test_a_usable_body_still_records_the_ban(self, app, env):
        """The control: ignoring every body would pass the tests above."""
        instance, user = env

        response = self._deliver_400(
            payload={'message': f'https://{PEER}/u/alice'})

        assert response.closed is True
        rows = ban_rows()
        assert len(rows) == 1 and rows[0][0] == user.id

    def test_an_ordinary_400_never_reaches_the_branch(self, app, env):
        """A 400 that says something else is not a ban."""
        response = self._deliver_400(payload={'message': f'https://{PEER}/u/alice'},
                                     text='some other problem')

        assert response.closed is True
        assert bans() == 0
