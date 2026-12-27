"""The name a peer publishes for an actor: `actor_name_from_ap`, and the places that read `preferredUsername`,
`name` and `publicKey` through a helper.

A peer may leave the name out, send another type, or send one longer than the column. Creating an actor
without a usable name is refused, because /u/, /c/ and /f/ look actors up by it. A refresh keeps the name
already stored and applies the rest of the document.
"""
import pytest

from app import db
from app.activitypub.util import actor_json_to_model, refresh_user_profile_task
from app.models import Community, Feed, User
from app.ap_values import actor_name_from_ap
from tests.factories import peer_actor_json, peer_instance
from tests.test_ap_refresh_profiles import (PEER, _person_document,
                                            _remote_user, _serve)


class TestActorNameFromAp:
    @pytest.mark.parametrize('document', [
        {},
        {'preferredUsername': None},
        {'preferredUsername': ''},
        {'preferredUsername': '   '},
        {'preferredUsername': 5},
        {'preferredUsername': 0},
        {'preferredUsername': True},
        {'preferredUsername': []},
        {'preferredUsername': {}},
        {'preferredUsername': ['alice']},
        {'preferredUsername': {'value': 'alice'}},
    ])
    def test_what_names_no_actor(self, document):
        assert actor_name_from_ap(document) is None

    def test_a_plain_name(self):
        assert actor_name_from_ap({'preferredUsername': 'alice'}) == 'alice'

    def test_padding_is_stripped(self):
        assert actor_name_from_ap({'preferredUsername': ' \t alice \n '}) == 'alice'

    def test_another_key(self):
        assert actor_name_from_ap({'name': 'Alice A'}, 'name') == 'Alice A'
        assert actor_name_from_ap({'preferredUsername': 'alice'}, 'name') is None

    def test_a_name_wider_than_the_column_is_cut_to_it(self):
        """`user_name` and `ap_preferred_username` are String(255). A longer value is a DataError at commit,
        which loses the whole session.
        """
        assert actor_name_from_ap({'preferredUsername': 'a' * 300}) == 'a' * 255
        assert actor_name_from_ap({'name': 'a' * 300}, 'name', limit=256) == 'a' * 256

    def test_it_is_stripped_before_it_is_cut(self):
        """Otherwise the padding uses up part of the column's width."""
        assert actor_name_from_ap({'preferredUsername': '  ' + 'a' * 255 + '  '}) \
            == 'a' * 255

    @pytest.mark.parametrize('document', [None, 'alice', 5, [], ()])
    def test_a_document_that_is_not_a_mapping(self, document):
        """actor_json_to_model gets whatever the peer's body parsed to."""
        assert actor_name_from_ap(document) is None


def _refresh_with(http_mock, value, key='preferredUsername'):
    """Serve a Person document whose `key` is `value` (removed when `value` is 'absent'), refresh, and return
    the user id.
    """
    user = _remote_user()
    uid = user.id
    document = _person_document()
    if value == 'absent':
        document.pop(key, None)
    else:
        document[key] = value
    _serve(http_mock, f'https://{PEER}/u/wakko', document)
    refresh_user_profile_task(uid)
    db.session.expire_all()
    return uid


class TestRefreshingAgainstAnUnusableName:
    """An exception here would roll the refresh back every time, so the actor would stay stale for ever."""

    @pytest.mark.parametrize('value', ['absent', None, 5, [], {}, True,
                                       ['wakko'], '', '   '])
    def test_the_refresh_completes(self, app, db_session, http_mock, value):
        uid = _refresh_with(http_mock, value)

        assert db.session.get(User, uid) is not None

    @pytest.mark.parametrize('value', ['absent', None, 5, [], {}, True,
                                       ['wakko'], '', '   '])
    def test_the_name_this_instance_holds_is_kept(self, app, db_session,
                                                  http_mock, value):
        """`/u/<name>` looks the actor up by this name, so an unusable one would make them unreachable."""
        uid = _refresh_with(http_mock, value)

        assert db.session.get(User, uid).user_name == 'wakko'

    @pytest.mark.parametrize('value', ['absent', None, 5, [], {}, True])
    def test_the_rest_of_the_document_is_still_applied(self, app, db_session,
                                                       http_mock, value):
        """An unusable name must not freeze the actor's key, title or `indexable`."""
        user = _remote_user()
        uid = user.id
        document = _person_document(fields={'indexable': False,
                                            'name': 'Wakko W'})
        if value == 'absent':
            del document['preferredUsername']
        else:
            document['preferredUsername'] = value
        _serve(http_mock, f'https://{PEER}/u/wakko', document)

        refresh_user_profile_task(uid)
        db.session.expire_all()

        refreshed = db.session.get(User, uid)
        assert refreshed.indexable is False
        assert refreshed.title == 'Wakko W'
        assert refreshed.public_key == '-----BEGIN PUBLIC KEY-----refreshed'


class TestRefreshingWithAUsableName:
    def test_a_renamed_actor_is_renamed(self, app, db_session, http_mock):
        """The control: always keeping the old name would pass every test above."""
        uid = _refresh_with(http_mock, 'wakko_renamed')

        assert db.session.get(User, uid).user_name == 'wakko_renamed'

    def test_a_padded_name_is_stripped(self, app, db_session, http_mock):
        uid = _refresh_with(http_mock, '  wakko_renamed  ')

        assert db.session.get(User, uid).user_name == 'wakko_renamed'

    def test_a_name_wider_than_the_column_is_cut(self, app, db_session, http_mock):
        """A DataError here would roll back the whole refresh, not just the name."""
        uid = _refresh_with(http_mock, 'w' * 300)

        assert db.session.get(User, uid).user_name == 'w' * 255


class TestTheTitleReadBesideIt:
    """The display name, `name`: an unusable value clears the title, a missing key leaves it alone."""

    @pytest.mark.parametrize('value', [5, [], {}, True, ['Wakko'], '   '])
    def test_an_unusable_title_becomes_empty(self, app, db_session, http_mock,
                                             value):
        uid = _refresh_with(http_mock, value, key='name')

        assert db.session.get(User, uid).title == ''

    def test_an_absent_name_leaves_the_title_alone(self, app, db_session,
                                                   http_mock):
        """A document with no `name` is not a request to clear the display name."""
        user = _remote_user()
        uid = user.id
        user.title = 'Held Title'
        db.session.commit()
        document = _person_document()
        assert 'name' not in document
        _serve(http_mock, f'https://{PEER}/u/wakko', document)

        refresh_user_profile_task(uid)
        db.session.expire_all()

        assert db.session.get(User, uid).title == 'Held Title'

    def test_a_usable_title_is_applied(self, app, db_session, http_mock):
        uid = _refresh_with(http_mock, '  Wakko W  ', key='name')

        assert db.session.get(User, uid).title == 'Wakko W'


UNUSABLE = [None, 5, [], {}, True, ['alice'], '', '   ']


class TestCreatingAPerson:
    @pytest.mark.parametrize('value', UNUSABLE)
    def test_an_unusable_name_is_refused_cleanly(self, app, db_session, value):
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER,
                                   fields={'preferredUsername': value})

        assert actor_json_to_model(document, 'alice', PEER) is None
        assert db.session.query(User).count() == 0

    def test_a_name_wider_than_the_column_is_cut(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER,
                                   fields={'preferredUsername': 'a' * 300})

        user = actor_json_to_model(document, 'alice', PEER)

        assert user.user_name == 'a' * 255
        assert user.ap_preferred_username == 'a' * 255

    @pytest.mark.parametrize('value', [5, [], {}, True, '   '])
    def test_an_unusable_display_name_leaves_no_title(self, app, db_session, value):
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER,
                                   fields={'name': value})

        assert actor_json_to_model(document, 'alice', PEER).title is None


class TestCreatingAGroup:
    @pytest.mark.parametrize('value', UNUSABLE)
    def test_an_unusable_name_is_refused_cleanly(self, app, db_session, value):
        peer_instance(PEER)
        document = peer_actor_json('Group', name='memes', server=PEER,
                                   fields={'preferredUsername': value})

        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_low_quality_is_decided_from_the_validated_name(self, app, db_session,
                                                            monkeypatch):
        """The low-quality test runs outside the constructor's try, so it must read the validated name, not the
        raw key.
        """
        from app import cache
        peer_instance(PEER)
        monkeypatch.setattr('app.activitypub.util.get_setting',
                            lambda key, default=None:
                            True if key == 'meme_comms_low_quality' else default)
        document = peer_actor_json('Group', name='  dankmemes  ', server=PEER)

        community = actor_json_to_model(document, '!dankmemes', PEER)

        assert community.name == 'dankmemes'
        assert community.low_quality is True
        cache.clear()

    def test_a_padded_name_and_title(self, app, db_session):
        peer_instance(PEER)
        document = peer_actor_json('Group', name='memes', server=PEER,
                                   fields={'preferredUsername': '  memes  ',
                                           'name': '  Memes  '})

        community = actor_json_to_model(document, '!memes', PEER)

        assert community.name == 'memes'
        assert community.title == 'Memes'


class TestThePublicKeyReadInTheSameConstructors:
    """An actor without a usable public key is refused: nothing it sends could be verified."""

    @pytest.mark.parametrize('value', ['not an object', 5, [], None,
                                       {'publicKeyPem': None},
                                       {'publicKeyPem': ''},
                                       {'publicKeyPem': 5},
                                       {'id': 'x'}])
    def test_a_person_with_no_usable_key_is_refused(self, app, db_session, value):
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER,
                                   fields={'publicKey': value})

        assert actor_json_to_model(document, 'alice', PEER) is None
        assert db.session.query(User).count() == 0

    def test_the_string_none_is_never_stored_as_a_key(self, app, db_session):
        """`str(None)` stored as the key would leave an actor that looks fine and whose every signature fails."""
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER,
                                   fields={'publicKey': {'publicKeyPem': None}})

        assert actor_json_to_model(document, 'alice', PEER) is None
        assert not db.session.query(User).filter(
            User.public_key == 'None').count()

    def test_a_usable_key_is_stored(self, app, db_session):
        """The control: refusing everything would pass the tests above."""
        peer_instance(PEER)
        document = peer_actor_json('Person', name='alice', server=PEER)

        user = actor_json_to_model(document, 'alice', PEER)

        assert user.public_key.startswith('-----BEGIN PUBLIC KEY-----')
