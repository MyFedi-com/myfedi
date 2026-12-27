"""`ensure_domains_match` says whether an activity's `id` and its actor are on the same host. It is a defence
against impersonation: a peer that claims an id on one domain for an actor on another is refused.

Every case is a document a peer could send, so malformed and hostile shapes are the point, not edge cases.
"""
import pytest

from app.activitypub.util import ensure_domains_match


class TestMatchingDomains:
    def test_actor_on_the_same_host_matches(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/activities/1',
            'actor': 'https://peer.example/u/alice',
        }) is True

    def test_attributed_to_string_on_the_same_host_matches(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': 'https://peer.example/u/alice',
        }) is True

    def test_attributed_to_list_of_strings_takes_the_first(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': ['https://peer.example/u/alice', 'https://other.example/u/bob'],
        }) is True

    def test_attributed_to_list_of_dicts_takes_the_first_person(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': [{'type': 'Person', 'id': 'https://peer.example/u/alice'}],
        }) is True


class TestMismatchedDomains:
    def test_actor_on_a_different_host_is_refused(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/activities/1',
            'actor': 'https://attacker.example/u/mallory',
        }) is False

    def test_attributed_to_a_different_host_is_refused(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': 'https://attacker.example/u/mallory',
        }) is False


class TestMissingParts:
    def test_no_id_is_refused(self, app):
        assert ensure_domains_match({'actor': 'https://peer.example/u/alice'}) is False

    def test_no_actor_and_no_attributed_to_is_refused(self, app):
        assert ensure_domains_match({'id': 'https://peer.example/activities/1'}) is False

    def test_an_empty_attributed_to_list_is_refused(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': [],
        }) is False

    def test_a_list_of_non_person_dicts_is_refused(self, app):
        """Only a Person or Podcast object, or a string, counts as the actor."""
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': [{'type': 'Service', 'id': 'https://peer.example/u/bot'}],
        }) is False

    def test_an_attributed_to_that_is_neither_a_string_nor_a_list_is_refused(self, app):
        """A bare object is neither of the shapes the function reads, so there is no actor."""
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'attributedTo': {'type': 'Person', 'id': 'https://peer.example/u/alice'},
        }) is False


class TestActorTakesPrecedenceOverAttributedTo:
    """`attributedTo` is read only when there is no `actor`."""

    def test_actor_wins_when_both_are_present(self, app):
        assert ensure_domains_match({
            'id': 'https://peer.example/notes/1',
            'actor': 'https://attacker.example/u/mallory',
            'attributedTo': 'https://peer.example/u/alice',
        }) is False


class TestHostComparisonIgnoresUserinfoAndPort:
    """Hosts are compared by urlparse's `hostname`, not `netloc`, which also carries userinfo and port. Neither
    identifies the host.
    """

    def test_userinfo_is_carried_whole_into_a_still_matching_comparison(self, app):
        """Both are really on attacker.example, so they match; the 'peer.example' in the userinfo is ignored."""
        assert ensure_domains_match({
            'id': 'https://peer.example@attacker.example/activities/1',
            'actor': 'https://peer.example@attacker.example/u/mallory',
        }) is True

    def test_userinfo_on_only_one_side_is_still_correctly_refused(self, app):
        """The id's real host is attacker.example, whatever its userinfo looks like."""
        assert ensure_domains_match({
            'id': 'https://peer.example@attacker.example/activities/1',
            'actor': 'https://peer.example/u/alice',
        }) is False

    def test_a_port_does_not_make_the_same_host_compare_unequal(self, app):
        """A peer may serve on a port other than the default."""
        assert ensure_domains_match({
            'id': 'https://peer.example:8443/activities/1',
            'actor': 'https://peer.example/u/alice',
        }) is True


class TestUnparseableHostsAreNeverTreatedAsMatching:
    """`host_of` gives '' for a host urlparse rejects (here, an unbalanced IPv6 bracket). Two of those must not
    count as a match, which takes the check that the id's host is not empty.
    """

    def test_two_unparseable_hosts_are_refused_not_matched(self, app):
        assert ensure_domains_match({
            'id': 'https://[unbalanced/activities/1',
            'actor': 'https://[also-unbalanced/u/alice',
        }) is False


class TestIdsThatAreNotStringsNeverMatch:
    """A peer's object id and actor are whatever JSON it sent. A number, an object or a list must be refused,
    not raise in `host_of`: an exception would lose the activity.
    """

    @pytest.mark.parametrize('activity', [
        {'id': 5, 'actor': 'https://peer.example/u/alice'},
        {'id': 'https://peer.example/notes/1', 'actor': {'id': 'https://peer.example/u/alice'}},
        {'id': ['https://peer.example/notes/1'], 'attributedTo': 'https://peer.example/u/alice'},
        {'id': 'https://peer.example/notes/1', 'attributedTo': [{'type': 'Person', 'id': 7}]},
    ])
    def test_a_non_string_id_or_actor_is_refused(self, activity):
        assert ensure_domains_match(activity) is False
