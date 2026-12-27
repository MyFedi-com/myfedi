"""`inbox_domain`, which reduces an ActivityPub URL or a bare domain to a lower-case host name, and four of the
lookups that use it: `instance_allowed`, `instance_banned`, `instance_online` and `instance_gone_forever`.
"""

import pytest

from app import db
from app.models import AllowedInstances, BannedInstances, Instance
from app.utils import (inbox_domain, instance_allowed, instance_banned,
                       instance_gone_forever, instance_online)


class TestInboxDomain:
    def test_a_url_is_reduced_to_its_hostname(self):
        assert inbox_domain('https://example.com/u/alice/inbox') == 'example.com'

    def test_the_result_is_lower_case(self):
        assert inbox_domain('https://Example.COM/inbox') == 'example.com'

    def test_plain_http_is_recognised_too(self):
        assert inbox_domain('http://example.com/inbox') == 'example.com'

    def test_a_bare_domain_is_passed_through_lower_cased(self):
        assert inbox_domain('Example.COM') == 'example.com'

    def test_a_port_is_dropped(self):
        assert inbox_domain('https://example.com:8443/inbox') == 'example.com'

    def test_the_empty_string_survives(self):
        assert inbox_domain('') == ''

    def test_an_ipv6_literal_is_put_in_one_spelling(self):
        """All of these are one address. A bare or bracketed address can come from the admin's list of bans."""
        spellings = ('https://[0:0::1]/inbox', 'https://[0:0:0:0:0:0:0:1]:8443/inbox', 'https://[::1]/inbox',
                     '[0:0::1]', '0:0::1', '::1')
        assert {inbox_domain(spelling) for spelling in spellings} == {'::1'}


class TestInstanceAllowed:
    def test_a_bare_domain_matches_its_row(self, app, db_session):
        db.session.add(AllowedInstances(domain='allowed.example'))
        db.session.commit()
        assert instance_allowed('allowed.example') is True

    def test_an_inbox_url_matches_the_same_row(self, app, db_session):
        db.session.add(AllowedInstances(domain='allowed.example'))
        db.session.commit()
        assert instance_allowed('https://Allowed.Example/u/bob/inbox') is True

    def test_surrounding_whitespace_is_ignored(self, app, db_session):
        db.session.add(AllowedInstances(domain='allowed.example'))
        db.session.commit()
        assert instance_allowed('  allowed.example  ') is True

    def test_an_unlisted_domain_is_not_allowed(self, app, db_session):
        db.session.add(AllowedInstances(domain='allowed.example'))
        db.session.commit()
        assert instance_allowed('https://other.example/inbox') is False

    def test_an_empty_value_is_refused(self, app, db_session):
        """An empty host comes from an address that could not be parsed, and the peer chooses the address."""
        assert instance_allowed('') is False
        assert instance_allowed(None) is False


class TestInstanceBanned:
    def test_a_bare_domain_matches_its_row(self, app, db_session):
        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()
        assert instance_banned('banned.example') is True

    def test_an_inbox_url_matches_the_same_row(self, app, db_session):
        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()
        assert instance_banned('https://Banned.Example/u/bob/inbox') is True

    def test_a_ban_on_an_ipv6_address_matches_every_spelling(self, app, db_session):
        db.session.add(BannedInstances(domain=inbox_domain('[::1]')))
        db.session.commit()
        assert instance_banned('https://[0:0::1]/u/bob/inbox') is True
        assert instance_banned('[0:0:0:0:0:0:0:1]') is True

    def test_surrounding_whitespace_is_ignored(self, app, db_session):
        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()
        assert instance_banned('  BANNED.example  ') is True

    def test_an_unlisted_domain_is_not_banned(self, app, db_session):
        db.session.add(BannedInstances(domain='banned.example'))
        db.session.commit()
        assert instance_banned('https://other.example/inbox') is False

    def test_an_empty_value_is_treated_as_banned(self, app, db_session):
        """Treated as banned for the same reason that `instance_allowed` refuses it. It also means that an instance row
        without a domain gets no deliveries.
        """
        assert instance_banned('') is True
        assert instance_banned(None) is True

    def test_a_wildcard_ban_still_matches(self, app, db_session):
        """The wildcard is compared with the host name, not with the URL that was given."""
        db.session.add(BannedInstances(domain='cum.**mp'))
        db.session.commit()
        assert instance_banned('https://cum.camp/inbox') is True


class TestInstanceOnline:
    def _instance(self, domain, dormant=False, gone_forever=False):
        instance = Instance(domain=domain, software='piefed', dormant=dormant,
                            gone_forever=gone_forever)
        db.session.add(instance)
        db.session.commit()
        return instance

    def test_a_bare_domain_matches_its_row(self, app, db_session):
        self._instance('peer.example')
        assert instance_online('peer.example') is True

    def test_an_inbox_url_matches_the_same_row(self, app, db_session):
        self._instance('peer.example')
        assert instance_online('https://Peer.Example/u/bob/inbox') is True

    def test_surrounding_whitespace_is_ignored(self, app, db_session):
        self._instance('peer.example')
        assert instance_online('  peer.example  ') is True

    def test_a_dormant_instance_is_not_online(self, app, db_session):
        self._instance('peer.example', dormant=True)
        assert instance_online('https://peer.example/inbox') is False

    def test_an_unknown_domain_is_not_online(self, app, db_session):
        assert instance_online('https://nobody.example/inbox') is False

    def test_an_empty_value_is_not_online(self, app, db_session):
        assert instance_online('') is False
        assert instance_online(None) is False


class TestInstanceGoneForever:
    def _instance(self, domain, gone_forever=False):
        instance = Instance(domain=domain, software='piefed', gone_forever=gone_forever)
        db.session.add(instance)
        db.session.commit()
        return instance

    def test_a_bare_domain_matches_its_row(self, app, db_session):
        self._instance('peer.example', gone_forever=True)
        assert instance_gone_forever('peer.example') is True

    def test_an_inbox_url_matches_the_same_row(self, app, db_session):
        self._instance('peer.example', gone_forever=True)
        assert instance_gone_forever('https://Peer.Example/u/bob/inbox') is True

    def test_surrounding_whitespace_is_ignored(self, app, db_session):
        self._instance('peer.example', gone_forever=True)
        assert instance_gone_forever('  peer.example  ') is True

    def test_a_live_instance_is_not_gone(self, app, db_session):
        self._instance('peer.example')
        assert instance_gone_forever('https://peer.example/inbox') is False

    def test_an_unknown_domain_counts_as_gone(self, app, db_session):
        assert instance_gone_forever('https://nobody.example/inbox') is True

    def test_an_empty_value_is_not_gone(self, app, db_session):
        assert instance_gone_forever('') is False
        assert instance_gone_forever(None) is False
