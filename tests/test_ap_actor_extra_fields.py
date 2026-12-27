"""An actor's `attachment` fields and its `publicKey`, on refresh and on create: `property_value_fields` and
`public_key_pem`, and refresh_user_profile_task and actor_json_to_model, which use them.

A peer can put anything in either key. A refresh that raises is rolled back whole, so the actor's name, bio and key
would not be updated while the peer sends it."""
import pytest

from app import db
from app.activitypub.util import (actor_json_to_model, refresh_user_profile_task)
from app.models import User, UserExtraField
from app.ap_values import property_value_fields, public_key_pem
from tests.factories import peer_actor_json, peer_instance
from tests.test_ap_refresh_profiles import (PEER, _person_document, _remote_user,
                                            _serve)

PEM = '-----BEGIN PUBLIC KEY-----refreshed'


class TestTheFieldsAPeerOffers:
    """property_value_fields: which entries become (name, value) pairs."""

    def test_a_proper_field(self):
        assert property_value_fields(
            [{'type': 'PropertyValue', 'name': 'Website',
              'value': 'https://me.test'}]) == [('Website', 'https://me.test')]

    def test_several_fields_keep_their_order(self):
        attachment = [{'type': 'PropertyValue', 'name': 'a', 'value': '1'},
                      {'type': 'PropertyValue', 'name': 'b', 'value': '2'}]

        assert property_value_fields(attachment) == [('a', '1'), ('b', '2')]

    @pytest.mark.parametrize('entry', [
        {'type': 'PropertyValue'},
        {'type': 'PropertyValue', 'value': 'x'},
        {'type': 'PropertyValue', 'name': 'n'},
        {'type': 'PropertyValue', 'name': 'n', 'value': 5},
        {'type': 'PropertyValue', 'name': 5, 'value': 'x'},
        {'type': 'PropertyValue', 'name': 'n', 'value': None},
        {'type': 'PropertyValue', 'name': None, 'value': 'x'},
        {'type': 'PropertyValue', 'name': ['n'], 'value': 'x'},
        {'value': 'x', 'name': 'n'},
        {'type': 'Image', 'name': 'n', 'value': 'x'},
        'a string',
        5,
        None,
        [],
    ])
    def test_an_entry_it_cannot_use_is_skipped(self, entry):
        assert property_value_fields([entry]) == []

    def test_a_usable_entry_beside_an_unusable_one_survives(self):
        """One bad field must not cost the others."""
        attachment = [{'type': 'PropertyValue'},
                      {'type': 'PropertyValue', 'name': 'ok', 'value': 'yes'},
                      5]

        assert property_value_fields(attachment) == [('ok', 'yes')]

    @pytest.mark.parametrize('attachment', ['a string', {}, 5, None])
    def test_an_attachment_that_is_not_a_list(self, attachment):
        assert property_value_fields(attachment) == []

    def test_both_sides_are_stripped(self):
        assert property_value_fields(
            [{'type': 'PropertyValue', 'name': '  a  ',
              'value': '  b  '}]) == [('a', 'b')]

    def test_both_sides_are_capped_at_the_column_width(self):
        """Both columns are String(1024), and a longer value would fail the whole refresh."""
        fields = property_value_fields(
            [{'type': 'PropertyValue', 'name': 'n' * 3000, 'value': 'v' * 3000}])

        assert [len(part) for part in fields[0]] == [1024, 1024]

    def test_a_mastodon_anchor_becomes_its_href(self):
        fields = property_value_fields(
            [{'type': 'PropertyValue', 'name': 'Site',
              'value': '<a href="https://me.test" rel="me">me.test</a>'}])

        assert fields == [('Site', 'https://me.test')]

    def test_a_value_mentioning_an_anchor_without_being_one(self):
        """The conversion must be safe on a value that only looks like markup."""
        fields = property_value_fields(
            [{'type': 'PropertyValue', 'name': 'Note', 'value': 'write <a > here'}])

        assert fields == [('Note', 'write <a > here')]


class TestThePublicKeyAPeerOffers:
    """public_key_pem: anything that is not a non-empty string is no key."""

    def test_a_proper_key(self):
        assert public_key_pem({'publicKey': {'publicKeyPem': PEM}}) == PEM

    @pytest.mark.parametrize('document', [
        {},
        {'publicKey': None},
        {'publicKey': 5},
        {'publicKey': 'a string'},
        {'publicKey': []},
        {'publicKey': {}},
        {'publicKey': {'publicKeyPem': None}},
        {'publicKey': {'publicKeyPem': 5}},
        {'publicKey': {'publicKeyPem': ''}},
        'a string',
        None,
    ])
    def test_what_offers_no_key(self, document):
        assert public_key_pem(document) is None


class TestRefreshingAnActorWithAwkwardFields:
    """Through the whole task, as an unusable field must not stop the rest of the refresh."""

    def refresh(self, http_mock, **fields):
        user = _remote_user()
        _serve(http_mock, user.ap_public_url, _person_document(fields=fields))
        refresh_user_profile_task(user.id)
        db.session.refresh(user)
        return user

    @pytest.mark.parametrize('attachment', [
        [{'type': 'PropertyValue'}],
        [{'type': 'PropertyValue', 'name': 'n'}],
        [{'type': 'PropertyValue', 'name': 'n', 'value': 5}],
        [{'type': 'PropertyValue', 'name': 5, 'value': 'x'}],
        [{'value': 'x', 'name': 'n'}],
        ['a string'],
        [5],
        [None],
        'not a list',
        5,
    ])
    def test_the_refresh_still_happens(self, app, db_session, http_mock, attachment):
        user = self.refresh(http_mock, attachment=attachment, name='Refreshed')

        assert user.title == 'Refreshed'
        assert user.ap_fetched_at is not None
        assert list(user.extra_fields) == []

    def test_a_usable_field_is_stored(self, app, db_session, http_mock):
        user = self.refresh(http_mock, attachment=[
            {'type': 'PropertyValue', 'name': 'Website', 'value': 'https://me.test'}])

        assert [(f.label, f.text) for f in user.extra_fields] == \
            [('Website', 'https://me.test')]

    def test_an_over_long_field_no_longer_loses_the_refresh(self, app, db_session,
                                                            http_mock):
        """An over-long value would only fail at the commit, after everything else had been applied."""
        user = self.refresh(http_mock, name='Refreshed', attachment=[
            {'type': 'PropertyValue', 'name': 'n' * 3000, 'value': 'v' * 3000}])

        assert user.title == 'Refreshed'
        assert len(user.extra_fields[0].label) == 1024

    def test_the_fields_are_replaced_not_appended(self, app, db_session, http_mock):
        user = _remote_user()
        db.session.add(UserExtraField(user_id=user.id, label='old', text='gone'))
        db.session.commit()
        _serve(http_mock, user.ap_public_url, _person_document(fields={'attachment': [
            {'type': 'PropertyValue', 'name': 'new', 'value': 'here'}]}))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert [(f.label, f.text) for f in user.extra_fields] == [('new', 'here')]

    def test_an_attachment_of_no_usable_fields_clears_the_old_ones(self, app,
                                                                   db_session,
                                                                   http_mock):
        """The peer sent its whole field list. That none of it can be read still means no fields."""
        user = _remote_user()
        db.session.add(UserExtraField(user_id=user.id, label='old', text='gone'))
        db.session.commit()
        _serve(http_mock, user.ap_public_url,
               _person_document(fields={'attachment': [5]}))

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert list(user.extra_fields) == []


class TestRefreshingAnActorWithNoUsableKey:
    """A refresh whose document has no usable key."""

    def refreshed_key(self, http_mock, public_key=...):
        user = _remote_user()
        user.public_key = 'the key we already hold'
        db.session.commit()
        document = _person_document(name=user.user_name)
        if public_key is ...:
            del document['publicKey']
        else:
            document['publicKey'] = public_key
        _serve(http_mock, user.ap_public_url, document)
        refresh_user_profile_task(user.id)
        db.session.refresh(user)
        return user

    @pytest.mark.parametrize('public_key', [..., None, 5, 'a string', {},
                                            {'publicKeyPem': None},
                                            {'publicKeyPem': ''}])
    def test_the_key_this_instance_holds_is_kept(self, app, db_session, http_mock,
                                                 public_key):
        """An actor that stops publishing a key has not rotated to none, and storing one that is not a key would break
        every signature check."""
        user = self.refreshed_key(http_mock, public_key)

        assert user.public_key == 'the key we already hold'

    def test_the_rest_of_the_refresh_still_applies(self, app, db_session, http_mock):
        user = _remote_user()
        document = _person_document(name=user.user_name, fields={'name': 'Refreshed'})
        del document['publicKey']
        _serve(http_mock, user.ap_public_url, document)

        refresh_user_profile_task(user.id)

        db.session.refresh(user)
        assert user.title == 'Refreshed'

    def test_a_real_rotation_is_applied(self, app, db_session, http_mock):
        user = self.refreshed_key(http_mock, {'publicKeyPem': PEM})

        assert user.public_key == PEM


class TestCreatingAnActorWithAwkwardFields:
    """actor_json_to_model uses the same helper but shortens the label for display, which a refresh does not."""

    def person(self, attachment):
        from tests.factories import peer_actor_json

        return peer_actor_json('Person', name='fieldy', server=PEER,
                               fields={'inbox': f'https://{PEER}/u/fieldy/inbox',
                                       'attachment': attachment})

    @pytest.fixture
    def peer(self, app, db_session, http_mock):
        from tests.factories import peer_instance

        peer_instance(PEER)

    @pytest.mark.parametrize('attachment', [
        [{'type': 'PropertyValue'}],
        [{'type': 'PropertyValue', 'name': 'n', 'value': 5}],
        ['a string'],
        [5],
        'not a list',
    ])
    def test_the_actor_is_still_created(self, peer, attachment):
        user = actor_json_to_model(self.person(attachment), 'fieldy', PEER)

        assert isinstance(user, User)
        assert list(user.extra_fields) == []

    def test_a_usable_field_is_stored_with_a_shortened_label(self, peer):
        user = actor_json_to_model(self.person([
            {'type': 'PropertyValue', 'name': 'L' * 80,
             'value': 'https://me.test'}]), 'fieldy', PEER)

        # 48, not 50: shorten_string keeps three characters for the ellipsis and appends one.
        label = user.extra_fields[0].label
        assert len(label) == 48 and label.endswith('…')
        assert user.extra_fields[0].text == 'https://me.test'


class TestAReposterFlag:
    """`reposter`: an account that reposts others' content says so in its document, and that is stored."""

    def test_on_create(self, app, db_session, http_mock):
        peer_instance(PEER)
        person = peer_actor_json('Person', name='bot', server=PEER,
                                 fields={'inbox': f'https://{PEER}/u/bot/inbox', 'reposter': True})

        assert actor_json_to_model(person, 'bot', PEER).reposter is True

    def test_on_refresh(self, app, db_session, http_mock):
        user = TestRefreshingAnActorWithAwkwardFields().refresh(http_mock, reposter=True)

        assert user.reposter is True


class TestALinkIsQueuedForChecking:
    """A remote person's new link is checked by this site."""

    def test_on_refresh_a_new_link_only(self, app, db_session, http_mock):
        from unittest.mock import patch
        user = _remote_user()
        _serve(http_mock, user.ap_public_url, _person_document(fields={'attachment': [
            {'type': 'PropertyValue', 'name': 'Site', 'value': 'https://me.test'}]}))
        with patch('app.activitypub.util.queue_link_check') as queued:
            refresh_user_profile_task(user.id)
            assert queued.call_count == 1
            refresh_user_profile_task(user.id)  # the same link again: its check stands
            assert queued.call_count == 1

    def test_on_create(self, app, db_session, http_mock):
        from unittest.mock import patch
        from tests.factories import peer_instance
        peer_instance(PEER)
        document = peer_actor_json('Person', name='linky', server=PEER, fields={
            'inbox': f'https://{PEER}/u/linky/inbox',
            'attachment': [{'type': 'PropertyValue', 'name': 'Site', 'value': 'https://me.test'}]})
        with patch('app.activitypub.util.queue_link_check') as queued:
            user = actor_json_to_model(document, 'linky', PEER)
        assert queued.call_args.args == (user,) and user.id is not None
