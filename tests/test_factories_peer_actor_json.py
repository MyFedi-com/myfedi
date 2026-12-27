"""peer_actor_json's `omit` parameter removes a key from the document, and raises for a key that is not there.

`omit` is how tests reach the missing-key side of a guard. If a misspelled key (`publickey`) were skipped, the document
would still hold the real one, and the test would run the ordinary path under a name that says otherwise.
"""
import pytest

from tests.factories import peer_actor_json


class TestOmitRemovesTheKey:
    """A named key is removed, wherever it came from."""

    def test_a_baseline_key_named_in_omit_is_gone_from_the_document(self):
        document = peer_actor_json(omit=('publicKey',))
        assert 'publicKey' not in document
        assert 'preferredUsername' in document, 'only the named key is removed'

    def test_a_key_supplied_through_fields_can_also_be_omitted(self):
        """`omit` is applied after `fields` is merged, so a test need not know which of the two put the key there."""
        document = peer_actor_json(fields={'summary': 'hello'}, omit=('summary',))
        assert 'summary' not in document


class TestOmitRejectsAKeyTheDocumentDoesNotHave:
    """A key that is not in the document raises instead of being skipped."""

    def test_a_misspelled_key_raises_key_error(self):
        with pytest.raises(KeyError):
            peer_actor_json(omit=('publickey',))

    def test_the_error_names_the_offending_key(self):
        """The likely mistake is a typo, so the message has to show it."""
        with pytest.raises(KeyError) as excinfo:
            peer_actor_json(omit=('publickey',))
        assert 'publickey' in str(excinfo.value)

    def test_the_error_lists_the_keys_that_are_available(self):
        """The keys differ per actor type, so the message lists the ones this document has."""
        with pytest.raises(KeyError) as excinfo:
            peer_actor_json(omit=('publickey',))
        message = str(excinfo.value)
        assert 'preferredUsername' in message
        assert 'publicKey' in message

    def test_a_key_valid_for_another_actor_type_still_raises(self):
        """'outbox' is in the Group and Feed documents but not in a Person's: the likely mistake when a test is copied.
        """
        assert 'outbox' in peer_actor_json('Group')
        with pytest.raises(KeyError):
            peer_actor_json('Person', omit=('outbox',))

    def test_one_bad_key_alongside_several_good_ones_still_raises(self):
        with pytest.raises(KeyError):
            peer_actor_json('Group', omit=('name', 'outbox', 'inbxo'))
