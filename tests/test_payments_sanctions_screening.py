"""Sanctions screening of bitcoin checkouts by the payer's location (app.geoip, app.payments.screening)."""
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import maxminddb
import pytest
from flask import current_app, request

from app import geoip
from app.geoip import country_of_ip
from app.payments.screening import DEFAULT_BLOCKED_COUNTRIES, blocked_countries, parse_countries, payer_country, \
    refused_country, sanctions_refusal
from app.usage_stats import ERROR_PAGE

PUBLIC = '8.8.8.8'


@pytest.fixture(autouse=True)
def fresh_readers():
    """The opened databases are kept in the module, so each test starts and ends with none."""
    geoip.reset()
    yield
    geoip.reset()


@pytest.fixture
def database(app, monkeypatch, tmp_path):
    """A configured database path, with the reader that opening it gives."""
    path = str(tmp_path / 'country.mmdb')
    monkeypatch.setitem(current_app.config, 'GEOIP_COUNTRY_DB', path)
    reader = MagicMock()
    with patch('app.geoip.maxminddb.open_database', return_value=reader) as opened:
        yield SimpleNamespace(path=path, reader=reader, opened=opened)


class TestCountryOfIp:
    def test_with_no_database_configured_it_is_unknown(self, app, monkeypatch):
        monkeypatch.setitem(current_app.config, 'GEOIP_COUNTRY_DB', '')
        assert country_of_ip(PUBLIC) == ''

    @pytest.mark.parametrize('ip', [None, '', 'not an address', '10.0.0.1', '127.0.0.1', '::1', '192.168.1.5'],
                             ids=['none', 'empty', 'garbage', 'private', 'loopback', 'v6-loopback', 'lan'])
    def test_an_address_in_no_country_is_unknown_and_not_looked_up(self, database, ip):
        assert country_of_ip(ip) == ''
        assert not database.reader.get.called

    def test_a_listed_address_gives_its_code_in_upper_case(self, database):
        database.reader.get.return_value = {'country': {'iso_code': 'ru'}}
        assert country_of_ip(f' {PUBLIC} ') == 'RU'
        database.reader.get.assert_called_once_with(PUBLIC)

    def test_an_ipv6_address_is_looked_up(self, database):
        database.reader.get.return_value = {'country': {'iso_code': 'IR'}}
        assert country_of_ip('2001:4860:4860::8888') == 'IR'

    @pytest.mark.parametrize('record', [None, 'text', {}, {'country': 'RU'}, {'country': {}},
                                        {'country': {'iso_code': 'RUS'}}, {'country': {'iso_code': 7}}],
                             ids=['unlisted', 'not-a-record', 'no-country', 'country-not-a-map', 'no-code', 'three-letters',
                                  'not-text'])
    def test_an_answer_without_a_two_letter_code_is_unknown(self, database, record):
        database.reader.get.return_value = record
        assert country_of_ip(PUBLIC) == ''

    def test_a_failed_lookup_is_unknown_and_logged(self, database):
        database.reader.get.side_effect = maxminddb.InvalidDatabaseError('corrupt')
        with patch.object(current_app.logger, 'warning') as warning:
            assert country_of_ip(PUBLIC) == ''
        assert 'corrupt' in warning.call_args.args[0]

    def test_the_database_is_opened_once(self, database):
        database.reader.get.return_value = {'country': {'iso_code': 'CU'}}
        country_of_ip(PUBLIC)
        country_of_ip('1.1.1.1')
        database.opened.assert_called_once_with(database.path)

    def test_a_missing_file_is_unknown_and_logged_once(self, app, monkeypatch, tmp_path):
        monkeypatch.setitem(current_app.config, 'GEOIP_COUNTRY_DB', str(tmp_path / 'absent.mmdb'))
        with patch.object(current_app.logger, 'warning') as warning:
            assert country_of_ip(PUBLIC) == ''
            assert country_of_ip(PUBLIC) == ''
        assert warning.call_count == 1 and 'absent.mmdb' in warning.call_args.args[0]

    def test_a_file_that_is_no_database_is_unknown(self, app, monkeypatch, tmp_path):
        path = tmp_path / 'garbage.mmdb'
        path.write_bytes(b'this is not a MaxMind database')
        monkeypatch.setitem(current_app.config, 'GEOIP_COUNTRY_DB', str(path))
        with patch.object(current_app.logger, 'warning') as warning:
            assert country_of_ip(PUBLIC) == ''
        assert warning.called

    def test_a_replaced_file_is_opened_again(self, database):
        first, second = MagicMock(), MagicMock()
        first.get.return_value = {'country': {'iso_code': 'RU'}}
        second.get.return_value = {'country': {'iso_code': 'FI'}}
        database.opened.side_effect = [first, second]
        with open(database.path, 'wb') as file:
            file.write(b'one')
        assert country_of_ip(PUBLIC) == 'RU'
        assert country_of_ip(PUBLIC) == 'RU'   # unchanged: not opened again
        with open(database.path + '.new', 'wb') as file:
            file.write(b'the next month')
        os.replace(database.path + '.new', database.path)   # as the monthly update puts it in place
        assert country_of_ip(PUBLIC) == 'FI'
        assert database.opened.call_count == 2 and not first.close.called

    def test_a_file_that_goes_away_is_tried_again(self, database):
        with open(database.path, 'wb') as file:
            file.write(b'one')
        database.reader.get.return_value = {'country': {'iso_code': 'CU'}}
        assert country_of_ip(PUBLIC) == 'CU'
        os.remove(database.path)
        database.opened.side_effect = OSError('no such file')
        with patch.object(current_app.logger, 'warning') as warning:
            assert country_of_ip(PUBLIC) == ''
            assert country_of_ip(PUBLIC) == ''
        assert warning.call_count == 1

    def test_reset_closes_what_was_opened(self, database, monkeypatch, tmp_path):
        database.reader.get.return_value = None
        country_of_ip(PUBLIC)
        database.opened.side_effect = OSError('gone')   # a path that cannot be opened is kept as None
        monkeypatch.setitem(current_app.config, 'GEOIP_COUNTRY_DB', str(tmp_path / 'other.mmdb'))
        country_of_ip(PUBLIC)
        geoip.reset()
        database.reader.close.assert_called_once_with()
        assert geoip._readers == {}


class TestTheList:
    def test_codes_are_read_from_any_separator(self):
        assert parse_countries(' ru, cu;ir\nkp  RU ') == ['CU', 'IR', 'KP', 'RU']

    @pytest.mark.parametrize('text', [None, '', ' , \n'])
    def test_nothing_is_an_empty_list(self, text):
        assert parse_countries(text) == []

    def test_what_is_no_two_letter_code_is_named(self):
        with pytest.raises(ValueError, match='RUS, X1'):
            parse_countries('RU RUS x1')

    @pytest.mark.parametrize('settings', [None, {}, {'url': 'https://pay.example'}])
    def test_until_a_list_is_saved_the_default_applies(self, settings):
        assert blocked_countries(settings) == frozenset(DEFAULT_BLOCKED_COUNTRIES)

    def test_the_default_list(self):
        assert sorted(DEFAULT_BLOCKED_COUNTRIES) == ['BY', 'CU', 'IR', 'KP', 'RU', 'VE']

    @pytest.mark.parametrize('saved, expected', [('', set()), ('CU IR', {'CU', 'IR'}), ('cu,ir', {'CU', 'IR'}),
                                                 (['ru', 'BAD', 7, ' kp '], {'RU', 'KP'}), (None, set()), (5, set())],
                             ids=['empty', 'text', 'lower-case', 'list', 'none', 'not-a-list'])
    def test_a_saved_list(self, saved, expected):
        assert blocked_countries({'blocked_countries': saved}) == expected


class TestPayerCountry:
    def test_an_onion_request_has_none(self, app):
        with app.test_request_context('/'), patch('app.payments.screening.is_onion_request', return_value=True), \
                patch('app.payments.screening.country_of_ip') as lookup:
            assert payer_country() == ''
        assert not lookup.called

    def test_the_address_is_looked_up(self, app):
        with app.test_request_context('/', environ_base={'REMOTE_ADDR': PUBLIC}), \
                patch('app.payments.screening.country_of_ip', return_value='VE') as lookup:
            assert payer_country() == 'VE'
        lookup.assert_called_once_with(PUBLIC)

    def test_a_header_the_operator_names_is_used(self, app, monkeypatch):
        monkeypatch.setitem(current_app.config, 'COUNTRY_SOURCE_HEADER', 'CF-IPCountry')
        with app.test_request_context('/', headers={'CF-IPCountry': ' by '}), \
                patch('app.payments.screening.country_of_ip') as lookup:
            assert payer_country() == 'BY'
        assert not lookup.called

    @pytest.mark.parametrize('value', ['XX1', 'T1'])
    def test_a_header_with_no_code_is_unknown(self, app, monkeypatch, value):
        monkeypatch.setitem(current_app.config, 'COUNTRY_SOURCE_HEADER', 'CF-IPCountry')
        with app.test_request_context('/', headers={'CF-IPCountry': value}):
            assert payer_country() == ''

    def test_without_the_header_the_address_is_looked_up(self, app, monkeypatch):
        monkeypatch.setitem(current_app.config, 'COUNTRY_SOURCE_HEADER', 'CF-IPCountry')
        with app.test_request_context('/'), patch('app.payments.screening.country_of_ip', return_value='KP'):
            assert payer_country() == 'KP'

    def test_a_header_nobody_named_is_ignored(self, app, monkeypatch):
        monkeypatch.setitem(current_app.config, 'COUNTRY_SOURCE_HEADER', '')
        with app.test_request_context('/', headers={'CF-IPCountry': 'RU'}), \
                patch('app.payments.screening.country_of_ip', return_value=''):
            assert payer_country() == ''


def screen(app, country, provider_kind='btcpay', settings=None):
    with app.test_request_context('/'), patch('app.payments.screening.payer_country', return_value=country):
        return refused_country(provider_kind, settings, 3, 9)


class TestScreening:
    def test_other_providers_are_not_screened(self, app):
        with patch('app.payments.screening.payer_country') as country:
            assert screen(app, 'RU', provider_kind='stripe') is None
        assert not country.called

    def test_an_empty_list_turns_it_off(self, app):
        assert screen(app, 'RU', settings={'blocked_countries': ''}) is None

    def test_a_payer_in_a_listed_country_is_refused_and_logged(self, app):
        with patch.object(app.logger, 'warning') as warning:
            assert screen(app, 'RU') == 'RU'
        assert 'offer 3' in warning.call_args.args[0] and 'user 9' in warning.call_args.args[0] \
            and 'RU' in warning.call_args.args[0]

    def test_a_payer_elsewhere_goes_on(self, app):
        with patch.object(app.logger, 'warning') as warning, patch.object(app.logger, 'info') as info:
            assert screen(app, 'US') is None
        assert not warning.called and not info.called

    def test_a_payer_whose_country_is_unknown_goes_on_and_is_logged(self, app):
        with patch.object(app.logger, 'info') as info:
            assert screen(app, '') is None
        assert 'unknown' in info.call_args.args[0] and 'offer 3' in info.call_args.args[0]

    def test_the_saved_list_is_what_counts(self, app):
        assert screen(app, 'RU', settings={'blocked_countries': 'CU'}) is None
        assert screen(app, 'CU', settings={'blocked_countries': 'CU'}) == 'CU'


class TestTheRefusal:
    def offer(self, kind='btcpay'):
        return SimpleNamespace(provider_kind=kind, id=4)

    def test_another_provider_is_never_refused(self, app):
        with patch('app.payments.screening.refused_country') as refused:
            assert sanctions_refusal(self.offer('paypal'), None) is None
        assert not refused.called

    def test_a_checkout_that_may_go_on(self, app):
        with patch('app.payments.screening.refused_country', return_value=None), \
                patch('app.payments.screening.btcpay_config', return_value=None):
            assert sanctions_refusal(self.offer(), None) is None

    def test_a_refused_checkout_says_why_and_is_451(self, app):
        user = SimpleNamespace(id=12)
        with patch('app.payments.screening.refused_country', return_value='IR') as refused, \
                patch('app.payments.screening.btcpay_config', return_value={'blocked_countries': 'IR'}), \
                patch('app.payments.screening.render_template', return_value='page') as render, \
                app.test_request_context('/donations/checkout'):
            assert sanctions_refusal(self.offer(), user) == ('page', 451)
            assert request.environ.get(ERROR_PAGE) is True   # the error page loads no usage beacon
        refused.assert_called_once_with('btcpay', {'blocked_countries': 'IR'}, 4, 12)
        assert 'cannot be accepted from your location' in render.call_args.kwargs['message']
