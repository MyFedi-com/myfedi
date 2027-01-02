"""Whether a hosted domain works (app/domain_check.py), what is said of it (app/domain_status.py), and who hears of it. Made-up
DNS answers; tests/test_dns_lookup.py asks real servers."""
# ruff: noqa: F811  (the fixtures imported from tests.test_member_sites are arguments here)
import datetime as dt
import ipaddress
import os
import ssl
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import respx
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from flask import g
from redis.exceptions import LockError
from sqlalchemy import event, inspect

import app.domain_check as checks
from app import db
from app.cli import register
from app.domain_check import (CHANGING, RIGHT, UNKNOWN, WRONG, Subject, Verdict, Wants, check_addresses, check_caa,
                              check_code, check_domains, check_domains_task, look, queue_domain_check, visit,
                              visit_address)
from app.domain_status import (ADDRESS, CAA, CERTIFICATE, CODE, IPV6, NO_ADDRESS, NO_ANSWER, SERVERS, SITE as SITE_DOWN,
                               own_setup, problem_text, statuses)
from app.email import send_site_works_email
from app.member_site_states import advance_member_sites
from app.member_sites import link_site, unlink_site
from app.models import Notification, SiteDomain, utcnow
from app.storefront import clear_domain_cache
from app.tables.admin_messages import EmailTemplate
from app.tables.domain_check import DomainCheck, begin_setup, end_setup
from app.tables.member_sites import FROZEN, MemberSite
from app.permissions import user_access
from app.tls_check import certificate_names
from config import Config
from tests.factories import grant_permission
from tests.test_branding import load_migration
from tests.test_member_sites import SITE, browser, env, owner, start, text_of, use  # noqa: F401  (fixtures)

OURS = '203.0.113.5'
OURS6 = '2001:db8::5'
THEIRS = '198.51.100.9'
WWW = f'www.{SITE}'
CODE_AT = f'_piefed-challenge.{SITE}'
UIS = pytest.mark.parametrize('ui', ['classic', 'modern'])


class FakeLookup:
    """Made-up answers: {(name, kinds): a list with one set for each server}. A name not in it has no records. `apexes`
    are the tops of zones; None when that cannot be found out."""

    def __init__(self, answers=None, apexes=(SITE,)):
        self.answers, self.apexes, self.asked = answers or {}, apexes, []

    def ask(self, name, *kinds):
        self.asked.append((name, ' '.join(kinds)))
        return [frozenset(said) for said in self.answers.get((name, ' '.join(kinds)), [set()])]

    def is_apex(self, name):
        return None if self.apexes is None else name in self.apexes


def addresses(*said):
    return check_addresses(FakeLookup({(SITE, 'A AAAA'): said}), SITE, frozenset({OURS, OURS6}))


class TestTheAddresses:
    @pytest.mark.parametrize('said', [[{OURS}], [{OURS6}], [{OURS, OURS6}], [{OURS}, {OURS, OURS6}]])
    def test_right(self, said):
        assert addresses(*said) == Verdict(RIGHT)

    @pytest.mark.parametrize('said, problem, detail', [
        ([set()], NO_ADDRESS, None), ([{THEIRS}], ADDRESS, THEIRS), ([{OURS, THEIRS}], ADDRESS, THEIRS),
        ([{OURS, '2001:db8::9'}], IPV6, '2001:db8::9'), ([{'2001:db8::9', THEIRS}], ADDRESS, THEIRS),
        ([{THEIRS}, set()], ADDRESS, THEIRS)])
    def test_wrong(self, said, problem, detail):
        assert addresses(*said) == Verdict(WRONG, problem, SITE, detail)

    def test_servers_that_disagree(self):
        assert addresses({OURS}, {THEIRS}) == Verdict(CHANGING, SERVERS, SITE)

    def test_no_answer(self):
        assert addresses() == Verdict(UNKNOWN, NO_ANSWER, SITE)


class TestTheCaaRecords:
    def judged(self, **answers):
        said = {(name.replace('_', '.'), 'CAA'): value for name, value in answers.items()}
        return check_caa(FakeLookup(said), SITE, frozenset({'letsencrypt.org'}))

    @pytest.mark.parametrize('records', [
        set(), {'issue letsencrypt.org'}, {'issue LetsEncrypt.org; validationmethods=http-01'}, {'issuewild other.example'},
        {'iodef mailto:a@b.example'}, {'issue other.example', 'issue letsencrypt.org'}, {'ISSUE letsencrypt.org'}])
    def test_allowed(self, records):
        assert self.judged(club_example=[records]) == Verdict(RIGHT)

    @pytest.mark.parametrize('records', [{'issue other.example'}, {'issue ;'}, {'issue '}])
    def test_not_allowed(self, records):
        assert self.judged(club_example=[records]) == Verdict(WRONG, CAA, SITE)

    def test_the_nearest_set_above_the_name_decides(self):
        other, ours = {'issue other.example'}, {'issue letsencrypt.org'}
        assert self.judged(example=[other]) == Verdict(WRONG, CAA, 'example')
        assert self.judged(club_example=[ours], example=[other]) == Verdict(RIGHT)

    def test_no_answer_on_the_way_up(self):
        assert self.judged(example=[]) == Verdict(UNKNOWN, NO_ANSWER, 'example')


@pytest.mark.parametrize('said, verdict', [
    ([{'abc'}], Verdict(RIGHT)), ([{' abc ', 'else'}], Verdict(RIGHT)), ([set()], Verdict(WRONG, CODE, CODE_AT)),
    ([{'ABC'}], Verdict(WRONG, CODE, CODE_AT)), ([{'abc'}, set()], Verdict(CHANGING, SERVERS, CODE_AT)),
    ([], Verdict(UNKNOWN, NO_ANSWER, CODE_AT))])
def test_the_code(said, verdict):
    assert check_code(FakeLookup({(CODE_AT, 'TXT'): said}), SITE, 'abc') == verdict


def good(**more):
    """Answers that are right for SITE and its www."""
    return {(SITE, 'A AAAA'): [{OURS}], (WWW, 'A AAAA'): [{OURS}], **more}


class TestALook:
    wants = Wants(frozenset({OURS}), frozenset({'letsencrypt.org'}), OURS)

    def look(self, lookup, visited=Verdict(RIGHT), **subject):
        subject = Subject(**{'id': 1, 'domain': SITE, 'code': None, 'works': False, 'visits': False, **subject})
        with patch.object(checks, 'Lookup', lambda seconds: lookup), \
                patch.object(checks, 'visit', side_effect=lambda name, address: visited) as visits:
            found = look(subject, self.wants)
        self.visited = [call.args[0] for call in visits.call_args_list]
        return found

    def test_everything_is_asked_of_a_domain_that_does_not_work_yet(self):
        lookup = FakeLookup(good())
        found = self.look(lookup, code='abc')
        assert found.www is True and found.addresses == found.caa == Verdict(RIGHT) and found.code.problem == CODE
        assert found.visit is None and {(SITE, 'CAA'), (WWW, 'CAA'), (CODE_AT, 'TXT')} <= set(lookup.asked)

    def test_a_working_domain_is_asked_for_its_addresses_and_code_alone(self):
        lookup = FakeLookup(good())
        found = self.look(lookup, works=True, code='abc')
        assert found.caa is None and {kinds for _name, kinds in lookup.asked} == {'A AAAA', 'TXT'}

    def test_a_name_under_somebodys_domain_needs_no_www(self):
        found = self.look(FakeLookup({(SITE, 'A AAAA'): [{OURS}]}, apexes=('example',)))
        assert found.www is False and found.worst() == Verdict(RIGHT)

    def test_a_www_that_is_wrong_makes_the_domain_wrong(self):
        found = self.look(FakeLookup({(SITE, 'A AAAA'): [{OURS}]}))
        assert found.worst() == Verdict(WRONG, NO_ADDRESS, WWW)

    def test_what_is_wrong_comes_before_what_is_unknown(self):
        found = self.look(FakeLookup({(SITE, 'A AAAA'): [], (WWW, 'A AAAA'): [{THEIRS}]}))
        assert found.worst() == Verdict(WRONG, ADDRESS, WWW, THEIRS)

    def test_both_names_are_visited_once_all_is_right(self):
        assert self.look(FakeLookup(good()), visits=True).visit == Verdict(RIGHT) and self.visited == [SITE, WWW]
        assert self.look(FakeLookup(), visits=True).visit is None and self.visited == []


@pytest.fixture
def certificates(tmp_path):
    """`certificates(name, expired=False)`: a self-signed certificate for the name, in a PEM file with its key."""
    def make(name, expired=False):
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.UTC)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        made = x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key()) \
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=9)) \
            .not_valid_after(now + dt.timedelta(days=-1 if expired else 9)) \
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False) \
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256())
        path = tmp_path / f'{name}-{expired}.pem'
        path.write_bytes(made.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        return path
    return make


@pytest.fixture
def web_server(monkeypatch):
    """`web_server(pem, status=200, drip=None)`: an HTTPS server on this machine whose authority visits know; its
    host:port. Its `asked` are the hosts and paths it was asked for. `drip` is sent again and again, without end, as
    more of the headers or of the body."""
    servers = []

    stop = threading.Event()

    def run(pem, status=200, drip=None):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                run.asked.append((self.headers['Host'], self.path))
                self.send_response(status)
                if drip != b'X-More: 1\r\n':
                    self.end_headers()
                self.flush_headers()
                while drip and not stop.wait(0.02):
                    self.wfile.write(drip)

            def log_message(self, *_args):
                pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        server.handle_error = lambda *_args: None   # a visitor who refuses the certificate hangs up
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(pem)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        servers.append(server)
        monkeypatch.setattr(checks, '_tls', lambda: ssl.create_default_context(cafile=pem))
        return f'127.0.0.1:{server.server_address[1]}'
    run.asked = []
    yield run
    stop.set()
    for server in servers:
        server.shutdown()
        server.server_close()


class TestTheVisit:
    @pytest.fixture(autouse=True)
    def for_real(self):
        """These visits go to servers on this machine, or nowhere, so they pass the suite's HTTP mock."""
        with respx.mock(assert_all_called=False) as router:
            router.route().pass_through()
            yield

    def test_a_site_that_answers_with_its_own_certificate(self, certificates, web_server):
        assert visit(SITE, web_server(certificates(SITE))) == Verdict(RIGHT) and web_server.asked == [(SITE, '/health')]

    @pytest.mark.parametrize('name, expired', [(SITE, True), ('other.example', False)])
    def test_a_certificate_that_is_no_good(self, certificates, web_server, name, expired):
        at = web_server(certificates(name, expired))
        assert visit(SITE, at) == Verdict(WRONG, CERTIFICATE, SITE) and web_server.asked == []

    def test_a_server_that_refuses_the_handshake(self, certificates, web_server, monkeypatch):
        """What Caddy does with a name it may have no certificate for."""
        at = web_server(certificates(SITE))
        newer = ssl.create_default_context()
        newer.set_ciphers('AES128-SHA')
        newer.maximum_version = ssl.TLSVersion.TLSv1_2
        monkeypatch.setattr(checks, '_tls', lambda: newer)
        assert visit(SITE, at).problem == CERTIFICATE

    @pytest.mark.parametrize('status', [503, 302, 404])
    def test_a_site_that_answers_something_else(self, certificates, web_server, status):
        assert visit(SITE, web_server(certificates(SITE), status)) == Verdict(WRONG, SITE_DOWN, SITE)

    def test_nobody_there(self):
        assert visit(SITE, '127.0.0.1:1') == Verdict(WRONG, SITE_DOWN, SITE)

    def test_a_connection_that_hangs_may_be_a_certificate_being_fetched(self, monkeypatch):
        def hang(*_args, **_kwargs):
            raise httpx.ConnectTimeout('slow')
        monkeypatch.setattr(httpx.Client, 'stream', hang)
        assert visit(SITE, 'caddy:443').problem == CERTIFICATE

    def test_a_body_without_end_is_not_read(self, certificates, web_server):
        began = time.monotonic()
        assert visit(SITE, web_server(certificates(SITE), drip=b'x' * 1000)) == Verdict(RIGHT)
        assert time.monotonic() - began < 5

    def test_headers_without_end_are_given_up_on(self, certificates, web_server, monkeypatch):
        """Each of them comes in time; all of them together do not."""
        monkeypatch.setattr(checks, 'VISIT_SECONDS', 1)
        began = time.monotonic()
        assert visit(SITE, web_server(certificates(SITE), drip=b'X-More: 1\r\n')) == Verdict(WRONG, SITE_DOWN, SITE)
        assert time.monotonic() - began < 5

    @pytest.mark.parametrize('addresses, set_to, at', [
        ((OURS, OURS6), '', OURS), ((OURS6, OURS), '', f'[{OURS6}]'), ((OURS,), 'caddy:443', 'caddy:443')])
    def test_it_goes_to_the_operators_own_address_whatever_the_name_says(self, addresses, set_to, at):
        config = {'SITE_ADDRESSES': tuple(map(ipaddress.ip_address, addresses)), 'SITE_HTTPS_ADDRESS': set_to}
        assert visit_address(config) == at

    def test_a_visit_trusts_the_authorities_browsers_do(self):
        context = checks._tls()
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname and context.get_ca_certs()


@pytest.fixture
def world(app, monkeypatch):
    """Domains are checked, and what the world answers: `world.dns` and `world.visits` may be changed between runs.
    `world.run(minutes)` checks as it would that many minutes from now. `world.mails` are those sent."""
    monkeypatch.setitem(app.config, 'SITE_ADDRESSES', (ipaddress.ip_address(OURS),))
    begun = utcnow().replace(microsecond=0)
    state = SimpleNamespace(dns=good(), visits=Verdict(RIGHT), visited=[], mails=[], apexes=(SITE,), begun=begun)

    def visited(name, address):
        state.visited.append(name)
        return state.visits

    def run(minutes=0):
        state.visited.clear()
        g.pop('admin_ids', None)   # a request's list of admins, which no job has
        monkeypatch.setattr(checks, 'utcnow', lambda: begun + dt.timedelta(minutes=minutes))
        done = check_domains()
        db.session.expire_all()
        return done
    state.run = run
    monkeypatch.setattr(checks, 'Lookup', lambda seconds: FakeLookup(state.dns, state.apexes))
    monkeypatch.setattr(checks, 'visit', visited)
    monkeypatch.setattr(checks, 'send_site_works_email', lambda user, domain: state.mails.append((user.id, domain)))
    return state


def row(env):
    return DomainCheck.query.filter_by(site_domain_id=env.club.id).first()


def told(user, subtype):
    return [note.title for note in Notification.query.filter_by(user_id=user.id, subtype=subtype)]


def at(world, minutes):
    return world.begun + dt.timedelta(minutes=minutes)


def runs(user, env):
    """Whether the member administers the domain now."""
    db.session.expire_all()
    return user_access('edit domain settings', user.id, on=env.club)


class TestAdomainOnItsWay:
    def test_it_gets_a_certificate_when_its_dns_is_right_and_works_when_it_answers(self, env, world):
        world.dns = {}
        world.run()
        assert (row(env).problem, row(env).problem_name, row(env).www) == (NO_ADDRESS, SITE, True)
        assert SITE not in certificate_names() and world.visited == []
        world.dns = good()
        world.run(1)
        assert row(env).dns_right_at == at(world, 1) and row(env).worked_at is None and world.visited == []
        assert (row(env).problem, row(env).problem_name) == (CERTIFICATE, SITE)
        assert {SITE, WWW} <= set(certificate_names())
        world.run(2)
        assert row(env).worked_at == at(world, 2) and row(env).problem is None and world.visited == [SITE, WWW]
        world.run(3)
        assert world.visited == [] and row(env).checked_at == at(world, 3)

    def test_a_refused_certificate_is_tried_again_after_a_quarter_of_an_hour(self, env, world):
        world.visits = Verdict(WRONG, CERTIFICATE, WWW)
        world.run()
        world.run(1)
        assert world.visited and row(env).uncertified_at == at(world, 1)
        world.run(15)
        assert world.visited == [] and (row(env).problem, row(env).problem_name) == (CERTIFICATE, WWW)
        world.visits = Verdict(RIGHT)
        world.run(16)
        assert row(env).worked_at == at(world, 16)

    def test_a_site_that_was_down_is_visited_again_at_once(self, env, world):
        world.visits = Verdict(WRONG, SITE_DOWN, SITE)
        world.run()
        world.run(1)
        assert row(env).problem == SITE_DOWN and row(env).uncertified_at is None
        world.run(2)
        assert world.visited == [SITE, WWW]

    def test_dns_that_goes_wrong_before_it_works_stops_the_visits_but_not_the_certificate(self, env, world):
        world.run()
        world.dns = {(SITE, 'A AAAA'): [{THEIRS}]}
        world.run(1)
        assert world.visited == [] and row(env).lost_since is None and row(env).problem == ADDRESS
        assert SITE in certificate_names()


class TestADomainThatWorked:
    @pytest.fixture(autouse=True)
    def working(self, env, world):
        world.run()
        world.run(1)
        assert row(env).worked_at is not None

    def test_it_is_lost_while_it_points_elsewhere(self, env, world):
        world.dns = good() | {(SITE, 'A AAAA'): [{THEIRS}]}
        world.run(2)
        world.run(3)
        assert row(env).lost_since == at(world, 2) and (row(env).problem, row(env).detail) == (ADDRESS, THEIRS)
        assert SITE in certificate_names()
        world.dns = good()
        world.run(4)
        assert row(env).lost_since is None and row(env).problem is None

    @pytest.mark.parametrize('said, problem', [([], NO_ANSWER), ([{OURS}, {THEIRS}], SERVERS)])
    def test_no_answer_and_a_change_under_way_neither_lose_nor_find_it(self, env, world, said, problem):
        world.dns = good() | {(SITE, 'A AAAA'): said}
        world.run(2)
        unknown = at(world, 2) if problem == NO_ANSWER else None
        assert row(env).lost_since is None and row(env).unknown_since == unknown and row(env).problem == problem
        world.dns = good() | {(SITE, 'A AAAA'): [{THEIRS}]}
        world.run(3)
        world.dns = good() | {(SITE, 'A AAAA'): said}
        world.run(4)
        assert row(env).lost_since == at(world, 3)
        world.dns = good()
        world.run(5)
        assert row(env).unknown_since is None and row(env).lost_since is None

    def test_what_is_not_known_of_the_zone_is_left_as_it_was(self, env, world):
        world.apexes = None
        world.run(2)
        assert row(env).www is True


class TestANameTheMemberBrought:
    @pytest.fixture
    def brought(self, env, world):
        start(env.member, env.gold)
        link_site(env.admin, env.member, env.club, own_name=True)
        return env.member

    def test_its_code_is_asked_for_and_the_wait_starts_when_its_dns_is_right(self, env, world, brought):
        code = row(env).code
        assert len(code) == 32 and row(env).started_at is None
        world.run()
        assert row(env).problem == CODE and SITE not in certificate_names()
        world.dns = good() | {(CODE_AT, 'TXT'): [{code}]}
        world.run(50)
        assert row(env).started_at == row(env).dns_right_at == at(world, 50) and told(env.admin, 'domain_waiting') == []
        world.run(51)
        assert row(env).worked_at is not None and world.mails == [(brought.id, SITE)]

    def test_a_code_taken_away_is_noticed_and_the_site_goes_on(self, env, world, brought):
        right = good() | {(CODE_AT, 'TXT'): [{row(env).code}]}
        world.dns = right
        world.run()
        world.run(1)
        world.dns = good()
        world.run(2)
        world.dns = good() | {(CODE_AT, 'TXT'): []}
        world.run(3)
        assert row(env).code_missing_since == at(world, 2) and row(env).unknown_since == at(world, 3)
        assert row(env).lost_since is None and SITE in certificate_names()
        world.dns = right
        world.run(4)
        assert row(env).code_missing_since is None and row(env).problem is None

    def test_a_name_that_pointed_here_before_it_was_linked_still_needs_the_code(self, env, world):
        world.run()
        world.run(1)
        start(env.member, env.gold)
        link_site(env.admin, env.member, env.club, own_name=True)
        world.run(2)
        assert row(env).problem == CODE and row(env).code_missing_since is None and row(env).worked_at is not None
        assert SITE in certificate_names() and world.mails == [] and not runs(env.member, env)
        world.dns = good() | {(CODE_AT, 'TXT'): [{row(env).code}]}
        world.run(3)
        world.run(4)
        assert runs(env.member, env) and world.mails == [(env.member.id, SITE)] and row(env).problem is None

    def test_they_administer_it_once_the_code_was_seen_and_for_good(self, env, world, brought):
        advance_member_sites()
        assert not runs(brought, env) and MemberSite.query.one().state == 'active'
        world.dns = {(CODE_AT, 'TXT'): [{row(env).code}]}
        world.run()
        assert row(env).proved_at == at(world, 0) and runs(brought, env) and row(env).dns_right_at is None
        world.dns = good()
        world.run(1)
        advance_member_sites()
        assert runs(brought, env)

    def test_a_proof_does_not_outlive_the_link(self, env, world, brought):
        world.dns = {(CODE_AT, 'TXT'): [{row(env).code}]}
        world.run()
        unlink_site(env.admin, MemberSite.query.one())
        assert row(env).proved_at is None and not runs(brought, env)
        link_site(env.admin, brought, env.club, own_name=True)
        world.run(1)
        assert row(env).proved_at is None and not runs(brought, env)

    def test_where_no_domain_is_checked_the_admins_word_is_enough(self, app, env, monkeypatch):
        monkeypatch.setitem(app.config, 'SITE_ADDRESSES', ())
        start(env.member, env.gold)
        link_site(env.admin, env.member, env.club, own_name=True)
        assert row(env).proved_at is not None and runs(env.member, env)


class TestWhoIsTold:
    def test_the_member_once_when_it_works(self, env, world, owner):
        for minutes in range(4):
            world.run(minutes)
        assert told(owner, 'domain_works') == [f'{SITE} works now.'] and world.mails == [(owner.id, SITE)]
        assert told(env.admin, 'domain_works') == []

    def test_a_member_without_an_address_and_mail_that_fails(self, env, world, owner, monkeypatch, caplog):
        def fail(user, domain):
            raise OSError('no mail')
        monkeypatch.setattr(checks, 'send_site_works_email', fail)
        world.run()
        assert world.run(1) == 3
        assert told(owner, 'domain_works') and f'no mail for account {owner.id}: OSError' in caplog.text
        DomainCheck.query.update({'worked_at': None})
        owner.email = None
        db.session.commit()
        caplog.clear()
        world.run(2)
        assert row(env).worked_at is not None and 'no mail' not in caplog.text

    def test_staff_once_after_twenty_minutes(self, env, world, owner):
        world.dns = {}
        db.session.get(DomainCheck, env.club.id).started_at = world.begun
        db.session.commit()
        world.run(19)
        assert told(env.admin, 'domain_waiting') == []
        world.run(20)
        world.run(21)
        assert told(env.admin, 'domain_waiting') == [f'{SITE} does not work yet. {SITE} has no address yet.']
        assert told(owner, 'domain_waiting') == [] and row(env).staff_told_at == at(world, 20)

    def test_nobody_for_a_domain_nobody_runs(self, env, world):
        world.run()
        world.run(1)
        world.dns = {}
        world.run(60)
        assert Notification.query.count() == 0 and world.mails == []


class TestTheJob:
    def test_it_looks_at_every_domain_served_over_https(self, env, world):
        db.session.add_all([SiteDomain(domain='abc.onion', scheme='http', federates=False),
                            SiteDomain(domain='plain.example', scheme='http', federates=False),
                            SiteDomain(domain='192.0.2.7', scheme='https', federates=False)])
        db.session.commit()
        clear_domain_cache()
        assert world.run() == 3 and DomainCheck.query.count() == 3
        assert 'plain.example' in certificate_names()

    def test_one_domains_failure_leaves_the_others(self, env, world, monkeypatch, caplog):
        other = env.other.id

        def failing(subject, wants):
            if subject.id == other:
                raise RuntimeError('secret detail')
            return look(subject, wants)
        monkeypatch.setattr(checks, 'look', failing)
        assert world.run() == 2
        assert f'domain {other} not checked: RuntimeError' in caplog.text and 'secret detail' not in caplog.text

    @pytest.mark.parametrize('meanwhile', ['deleted', 'linked'])
    def test_a_domain_that_changed_while_it_was_looked_at_is_left_alone(self, env, world, monkeypatch, meanwhile):
        world.run()
        club = env.club.id
        subject = next(each for each in checks._subjects(utcnow()) if each.id == club)
        found = look(subject, TestALook.wants)
        if meanwhile == 'deleted':
            db.session.delete(env.club)
        else:
            begin_setup(club, True)
        db.session.commit()
        checks._store(subject, found, at(world, 9))
        left = DomainCheck.query.filter_by(site_domain_id=club).first()
        assert left is None if meanwhile == 'deleted' else left.checked_at == at(world, 0)

    def test_the_task_runs_once_at_a_time(self, app, env, monkeypatch, caplog):
        ran = []
        monkeypatch.setattr(checks, 'check_domains', lambda: ran.append(1))
        monkeypatch.setattr('app.redis_client', SimpleNamespace(lock=lambda *_args, **_kwargs: nullcontext()))
        monkeypatch.setattr('app.extensions.redis_client', SimpleNamespace(lock=lambda *_args, **_kwargs: nullcontext()))
        check_domains_task()
        assert ran == [1]

        def busy(*_args, **_kwargs):
            raise LockError('held')
        monkeypatch.setattr('app.extensions.redis_client', SimpleNamespace(lock=busy))
        check_domains_task()
        assert ran == [1]

    def test_it_is_queued_every_minute_where_there_are_addresses(self, app, env, monkeypatch):
        with patch.object(check_domains_task, 'apply_async') as queued:
            queue_domain_check()
            assert not queued.called
            monkeypatch.setitem(app.config, 'SITE_ADDRESSES', (ipaddress.ip_address(OURS),))
            if 'send-queue' not in app.cli.commands:
                register(app)
            with patch('app.cli.sleep'):
                app.test_cli_runner().invoke(args=['send-queue'])
        queued.assert_called_once_with(expires=60)


class TestTheSetup:
    def test_linking_starts_the_wait_and_unlinking_ends_it(self, env, owner):
        assert row(env).started_at is not None and row(env).code is None
        unlink_site(env.admin, MemberSite.query.one())
        assert row(env).started_at is None
        link_site(env.admin, env.member, env.club, own_name=True)
        first = row(env).code
        unlink_site(env.admin, MemberSite.query.one())
        assert first and row(env).code is None
        link_site(env.admin, env.member, env.club, own_name=True)
        assert row(env).code not in (None, first)

    def test_a_domain_that_works_has_nothing_to_wait_for(self, env):
        db.session.add(DomainCheck(site_domain_id=env.club.id, worked_at=utcnow()))
        db.session.commit()
        begin_setup(env.club.id, False)
        db.session.commit()
        assert row(env).started_at is None

    def test_ending_what_never_began(self, env):
        end_setup(env.other.id)
        assert DomainCheck.query.count() == 0


class TestTheSettings:
    def test_certificates_as_ever_without_addresses(self, env):
        assert SITE in certificate_names() and statuses() is None

    def configured(self, **environment):
        return subprocess.run([sys.executable, '-c',  # noqa: S603 - our own command
                               'from config import Config as c; '
                               'print(*c.SITE_ADDRESSES, *c.CERTIFICATE_AUTHORITIES, c.SITE_HTTPS_ADDRESS)'],
                              env={**os.environ, **environment}, capture_output=True, text=True)

    def test_they_are_read_from_the_environment(self):
        assert Config.SITE_ADDRESSES == () and Config.CERTIFICATE_AUTHORITIES == ('letsencrypt.org',)
        said = self.configured(SITE_ADDRESSES=f' {OURS},2001:DB8:0::5,', CERTIFICATE_AUTHORITIES='A.example, b.example',
                               SITE_HTTPS_ADDRESS='caddy:443')
        assert said.stdout.split() == [OURS, OURS6, 'a.example', 'b.example', 'caddy:443']

    def test_an_address_that_is_none_stops_the_process(self):
        said = self.configured(SITE_ADDRESSES=f'{OURS},oops')
        assert said.returncode and "'oops' does not appear to be an IPv4 or IPv6 address" in said.stderr


@pytest.mark.parametrize('problem, words', [
    (NO_ADDRESS, 'x.example has no address yet.'), (ADDRESS, 'x.example points to 198.51.100.9.'),
    (IPV6, "x.example has an IPv6 address that is not this site's, 198.51.100.9: remove that AAAA record."),
    (CAA, 'A CAA record of x.example does not allow letsencrypt.org.'),
    (CODE, 'The TXT record with the code is missing at x.example.'),
    (SERVERS, 'The name servers of x.example do not agree yet: a change is on its way to all of them.'),
    (CERTIFICATE, 'The certificate of x.example is not ready.'),
    (SITE_DOWN, 'x.example did not answer as it should over HTTPS.'),
    (NO_ANSWER, 'The name servers of x.example did not answer.')])
def test_each_problem_in_words(app, problem, words):
    with app.test_request_context():
        assert problem_text(problem, 'x.example', THEIRS) == words


@UIS
class TestThePages:
    def test_the_domains_page_says_how_each_is(self, env, world, browser, ui):
        use(ui)
        admin = browser(env.admin)
        world.run()
        page = text_of(admin.get('/admin/domains'))
        assert f'Waiting : The certificate of {SITE} is not ready.'.replace(' :', ':') in page.replace(' :', ':')
        assert 'Waiting: other.example has no address yet.' in page.replace(' :', ':') and 'Looked at' in page
        world.run(1)
        assert 'Works' in text_of(admin.get('/admin/domains'))
        world.dns = good() | {(SITE, 'A AAAA'): []}
        world.run(2)
        assert 'Unknown' in text_of(admin.get('/admin/domains'))
        world.dns = {}
        world.run(3)
        assert f'Lost since {at(world, 3):%Y-%m-%d %H:%M}' in text_of(admin.get('/admin/domains'))

    def test_it_makes_no_query_for_each_domain(self, env, world, browser, ui):
        use(ui)
        admin = browser(env.admin)
        world.run()

        def asked():
            statements = []

            def note(_conn, _cursor, statement, *_rest):
                if 'FROM domain_check' in statement:
                    statements.append(statement)
            event.listen(db.engine, 'before_cursor_execute', note)
            try:
                assert admin.get('/admin/domains').status_code == 200
            finally:
                event.remove(db.engine, 'before_cursor_execute', note)
            return len(statements)
        assert asked() == 1

    def test_it_says_nothing_where_domains_are_not_checked_or_to_others(self, env, world, browser, ui, monkeypatch):
        use(ui)
        world.run()
        branding = env.person('brander')
        grant_permission(branding, 'edit domain branding')
        assert 'Looked at' not in text_of(browser(branding).get('/admin/domains'))
        monkeypatch.setitem(env.app.config, 'SITE_ADDRESSES', ())
        assert 'Looked at' not in text_of(browser(env.admin).get('/admin/domains'))

    def test_the_member_sees_which_records_to_set(self, env, world, browser, ui):
        use(ui)
        start(env.member, env.gold)
        link_site(env.admin, env.member, env.club, own_name=True)
        world.dns = {(SITE, 'A AAAA'): [{'198.51.100.9'}]}
        world.run()
        code, member = row(env).code, browser(env.member)
        page = text_of(member.get('/user/settings/subscription'))
        assert f'Set these records where you manage the DNS of {SITE}.' in page and f'{SITE} points to {THEIRS}.' in page
        assert f'{SITE} A {OURS}' in page and f'{WWW} A {OURS}' in page and f'{CODE_AT} TXT {code}' in page
        assert f'Keep the TXT record {CODE_AT}, with the value {code}' in page
        assert f'You administer {SITE} once its TXT record shows' in page and 'Administer it' not in page
        world.dns = good() | {(CODE_AT, 'TXT'): [{code}]}
        world.run(1)
        world.run(2)
        page = text_of(member.get('/user/settings/subscription'))
        assert 'Administer it' in page and 'Set these records' not in page and f'{SITE} A {OURS}' not in page and 'Keep the TXT record' in page
        assert code not in text_of(browser(env.person('stranger')).get('/user/settings/subscription'))

    def test_the_member_whose_name_we_hold_sets_nothing(self, env, world, owner, browser, ui):
        use(ui)
        world.run()
        page = text_of(browser(owner).get('/user/settings/subscription'))
        assert f'We are setting {SITE} up' in page and 'TXT' not in page


class TestTheMembersOwnDomain:
    def test_what_there_is_to_show(self, env, world, owner):
        assert own_setup(owner).records == [] and own_setup(env.admin) is None
        DomainCheck.query.delete()
        assert own_setup(owner) is None

    def test_nothing_while_it_is_frozen_or_domains_are_not_checked(self, app, env, world, owner, monkeypatch):
        MemberSite.query.one().state = FROZEN
        db.session.commit()
        assert own_setup(owner) is None
        MemberSite.query.one().state = 'active'
        monkeypatch.setitem(app.config, 'SITE_ADDRESSES', ())
        assert own_setup(owner) is None

    def test_an_ipv6_address_is_an_aaaa_record(self, app, env, world, monkeypatch):
        monkeypatch.setitem(app.config, 'SITE_ADDRESSES', (ipaddress.ip_address(OURS), ipaddress.ip_address(OURS6)))
        start(env.member, env.gold)
        link_site(env.admin, env.member, env.club, own_name=True)
        assert [(record.name, record.kind) for record in own_setup(env.member).records] == [
            (SITE, 'A'), (SITE, 'AAAA'), (CODE_AT, 'TXT')]


class TestTheEmail:
    @pytest.fixture
    def sent(self, env):
        with patch('app.email.send_email') as mail:
            yield lambda: (send_site_works_email(env.member, SITE), mail.call_args)[1]

    def test_its_own_text(self, env, sent):
        call = sent()
        assert call.args == (f'{SITE} works now.',) and call.kwargs['recipients'] == [env.member.email]
        assert f'https://{SITE}' in call.kwargs['text_body'] and f'href="https://{SITE}"' in call.kwargs['html_body']

    def test_an_admins_text(self, env, sent):
        db.session.add(EmailTemplate(key='site_works', subject='{domain} is up', body='See {domain_url}'))
        db.session.commit()
        call = sent()
        assert call.args == (f'{SITE} is up',) and f'https://{SITE}' in call.kwargs['text_body']


def test_the_migrations_go_up_and_down(env):
    """A domain hosted already counts as working: its certificate must not wait for a check."""
    first, proved = load_migration('f2b7d9c4a1e8_*.py'), load_migration('c4e8a1d7b3f6_*.py')
    connection = db.session.connection()

    def shape():
        found = inspect(connection)
        if not found.has_table('domain_check'):
            return None
        return ([(column['name'], str(column['type']), column['nullable']) for column in found.get_columns('domain_check')],
                [(key['name'], key['options'].get('ondelete')) for key in found.get_foreign_keys('domain_check')])

    with Operations.context(MigrationContext.configure(connection)):
        made_by_the_models = shape()
        proved.downgrade()
        first.downgrade()
        assert shape() is None
        first.upgrade()
        connection.exec_driver_sql("UPDATE domain_check SET code = 'abc' WHERE site_domain_id = %s", (env.club.id,))
        proved.upgrade()
        columns, keys = shape()
        assert (sorted(columns), keys) == (sorted(made_by_the_models[0]), made_by_the_models[1])
    rows = connection.exec_driver_sql('SELECT count(*), count(dns_right_at), count(worked_at) FROM domain_check').one()
    assert tuple(rows) == (3, 3, 3)
    assert connection.exec_driver_sql('SELECT site_domain_id FROM domain_check WHERE proved_at IS NOT NULL').all() == [
        (env.club.id,)]
    db.session.rollback()
