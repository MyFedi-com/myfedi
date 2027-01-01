"""Asking a zone's own name servers (app/dns_lookup.py), against DNS servers on this machine's loopback addresses."""
import socket
import struct
import threading

import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.resolver
import dns.rrset
import pytest

from app import dns_lookup
from app.dns_lookup import Lookup
from app.pinned_http import is_refused_address

RESOLVER, ONE, TWO, PARENT, OTHER = '127.0.0.53', '127.0.0.1', '127.0.0.2', '127.0.0.3', '127.0.0.4'


class Server:
    """A name server at `address`. `records` are its answers, {(name, kind): [value]}; `refers` the delegations it
    knows, {zone: [name server]}. `silent`, `rcode`, `truncates`, `junk` and `claims` (the AA flag) make it a bad one."""

    def __init__(self, address, port=0):
        self.address, self.records, self.refers, self.asked = address, {}, {}, []
        self.silent = self.truncates = self.junk = False
        self.rcode, self.claims = None, True
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind((address, port))
        self.port = self.udp.getsockname()[1]
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind((address, self.port))
        self.tcp.listen()
        self.threads = [threading.Thread(target=run, daemon=True) for run in (self._udp, self._tcp)]
        for thread in self.threads:
            thread.start()

    def close(self):
        for sock in (self.udp, self.tcp):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass   # a UDP socket is not connected, and wakes up all the same
            sock.close()
        for thread in self.threads:
            thread.join(5)

    def _udp(self):
        while True:
            try:
                data, peer = self.udp.recvfrom(4096)
            except OSError:
                return
            if not data:
                return
            if self.silent:
                continue
            reply = b'junk' if self.junk else self.answer(data, self.truncates).to_wire()
            self.udp.sendto(reply, peer)

    def _tcp(self):
        while True:
            try:
                peer, _address = self.tcp.accept()
            except OSError:
                return
            with peer:
                size, = struct.unpack('!H', peer.recv(2))
                wire = self.answer(peer.recv(size), False).to_wire()
                peer.sendall(struct.pack('!H', len(wire)) + wire)

    def answer(self, data, truncated):
        query = dns.message.from_wire(data)
        question = query.question[0]
        name, kind = question.name, dns.rdatatype.to_text(question.rdtype)
        self.asked.append((name.to_text(), kind))
        reply = dns.message.make_response(query)
        reply.flags |= dns.flags.RA
        if self.rcode is not None:
            reply.set_rcode(self.rcode)
            return reply
        for zone, servers in self.refers.items():
            if name.to_text().endswith(zone):
                reply.authority.append(dns.rrset.from_text(zone, 60, 'IN', 'NS', *servers))
                return reply
        if self.claims:
            reply.flags |= dns.flags.AA
        if truncated:
            reply.flags |= dns.flags.TC
            return reply
        at = name.to_text()
        while (at, 'CNAME') in self.records:
            target = self.records[at, 'CNAME'][0]
            reply.answer.append(dns.rrset.from_text(at, 60, 'IN', 'CNAME', target))
            at = target
        if (at, kind) in self.records:
            reply.answer.append(dns.rrset.from_text(at, 60, 'IN', kind, *self.records[at, kind]))
        elif at == name.to_text() and all(known != at for known, _kind in self.records):
            reply.set_rcode(dns.rcode.NXDOMAIN)
        return reply


def zone(name, *hosts):
    """What a resolver knows of a zone."""
    return {(name, 'SOA'): [f'ns.{name} admin.{name} 1 60 60 60 60'], (name, 'NS'): list(hosts)}


@pytest.fixture
def servers(monkeypatch):
    """A resolver that knows club.example, served by ONE and TWO, and other.example, by OTHER; and PARENT, which serves
    the zone above."""
    first = Server(RESOLVER)
    made = {RESOLVER: first, **{address: Server(address, first.port) for address in (ONE, TWO, PARENT, OTHER)}}
    first.records = {
        **zone('example.', 'up.example.'), **zone('club.example.', 'one.example.', 'two.example.'),
        **zone('other.example.', 'far.example.'),
        ('up.example.', 'A'): [PARENT], ('one.example.', 'A'): [ONE], ('two.example.', 'A'): [TWO],
        ('far.example.', 'A'): [OTHER]}
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers, resolver.port = [RESOLVER], first.port
    monkeypatch.setattr(dns_lookup.dns.resolver, 'Resolver', lambda: resolver)
    monkeypatch.setattr(dns_lookup, 'is_refused_address',
                        lambda ip: not str(ip).startswith('127.') and is_refused_address(ip))
    monkeypatch.setattr(dns_lookup, 'QUERY_SECONDS', 0.3)
    yield made
    for server in made.values():
        server.close()


@pytest.fixture
def lookup(servers):
    return Lookup(10, servers[RESOLVER].port)


def both(servers, records):
    servers[ONE].records = servers[TWO].records = records


def test_every_server_of_the_zone_is_asked_for_all_kinds(servers, lookup):
    both(servers, {('club.example.', 'A'): ['203.0.113.5'], ('club.example.', 'AAAA'): ['2001:DB8:0::5']})
    assert lookup.ask('club.example', 'A', 'AAAA') == [frozenset({'203.0.113.5', '2001:db8::5'})] * 2


def test_servers_that_disagree_are_told_apart(servers, lookup):
    servers[ONE].records = {('club.example.', 'A'): ['203.0.113.5']}
    servers[TWO].records = {('club.example.', 'A'): ['198.51.100.9']}
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}, {'198.51.100.9'}]


def test_a_name_that_does_not_exist_is_an_answer(servers, lookup):
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    assert lookup.ask('www.club.example', 'A') == [frozenset()] * 2


def test_txt_strings_are_joined_and_caa_is_its_tag_and_value(servers, lookup):
    both(servers, {('club.example.', 'TXT'): ['"ab" "cd"', r'"\255"'],
                   ('club.example.', 'CAA'): ['0 issue "letsencrypt.org; x=y"']})
    assert lookup.ask('club.example', 'TXT')[0] == {'abcd', '\ufffd'}
    assert lookup.ask('club.example', 'CAA')[0] == {'issue letsencrypt.org; x=y'}


def test_a_cut_off_answer_is_asked_for_again_over_tcp(servers, lookup):
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    servers[ONE].truncates = True
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}] * 2


@pytest.mark.parametrize('fault', [{'silent': True}, {'junk': True}, {'rcode': dns.rcode.SERVFAIL},
                                   {'rcode': dns.rcode.REFUSED}, {'claims': False}])
def test_a_server_that_says_nothing_of_use_is_left_out(servers, lookup, fault):
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    for name, value in fault.items():
        setattr(servers[ONE], name, value)
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}]


def test_a_silent_server_is_asked_once(servers, lookup):
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    servers[ONE].silent = True
    lookup.ask('club.example', 'A', 'AAAA')
    servers[ONE].silent = False
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}] and servers[ONE].asked == []


def test_a_cname_within_the_zone_is_the_servers_to_follow(servers, lookup):
    both(servers, {('www.club.example.', 'CNAME'): ['club.example.'], ('club.example.', 'A'): ['203.0.113.5']})
    assert lookup.ask('www.club.example', 'A', 'AAAA') == [{'203.0.113.5'}] * 2


def test_a_cname_out_of_the_zone_is_followed_once(servers, lookup):
    both(servers, {('www.club.example.', 'CNAME'): ['host.other.example.']})
    servers[OTHER].records = {('host.other.example.', 'A'): ['203.0.113.5']}
    assert lookup.ask('www.club.example', 'A') == [{'203.0.113.5'}]


def test_cnames_that_go_round_end_without_an_answer(servers, lookup):
    both(servers, {('www.club.example.', 'CNAME'): ['host.other.example.']})
    servers[OTHER].records = {('host.other.example.', 'CNAME'): ['www.club.example.']}
    assert lookup.ask('www.club.example', 'A') == []


def test_a_chain_too_long_to_read_is_no_answer(servers, lookup):
    both(servers, {(f'a{n}.club.example.', 'CNAME'): [f'a{n + 1}.club.example.'] for n in range(20)})
    assert lookup.ask('a0.club.example', 'A') == []


def test_a_name_registered_a_moment_ago_is_found_through_its_parent(servers, lookup):
    """The resolver still says that new.example does not exist; the zone above knows better."""
    servers[PARENT].refers = {'new.example.': ['one.example.']}
    servers[ONE].records = {('new.example.', 'A'): ['203.0.113.5']}
    assert lookup.ask('new.example', 'A') == [{'203.0.113.5'}] and lookup.is_apex('new.example') is True


def test_a_referral_that_leads_nowhere_ends(servers, lookup):
    """Up, sideways or to itself: not below the zone that was asked."""
    servers[PARENT].refers = {'new.example.': ['up.example.']}
    assert lookup.ask('new.example', 'A') == []
    both(servers, {})
    for server in (servers[ONE], servers[TWO]):
        server.refers = {'example.': ['up.example.']}
    assert lookup.ask('club.example', 'A') == []


def test_whether_a_name_is_the_top_of_a_zone(servers, lookup):
    assert lookup.is_apex('club.example') is True and lookup.is_apex('forum.club.example') is False


def test_a_resolver_that_does_not_answer_leaves_it_unknown(servers, lookup):
    servers[RESOLVER].rcode = dns.rcode.SERVFAIL
    assert lookup.ask('club.example', 'A') == [] and lookup.is_apex('club.example') is None


def test_a_server_at_an_address_we_do_not_fetch_from_is_never_asked(servers, lookup):
    known = servers[RESOLVER].records
    known['one.example.', 'A'] = ['10.0.0.1']
    known['one.example.', 'AAAA'] = ['::1']
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}]
    assert lookup._zone(dns.name.from_text('club.example')).servers == (TWO,)


def test_a_server_whose_address_is_not_known_is_left_out(servers, lookup):
    del servers[RESOLVER].records['one.example.', 'A']
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}] and servers[ONE].asked == []


def test_only_so_many_servers_are_asked(servers, lookup, monkeypatch):
    monkeypatch.setattr(dns_lookup, 'MAX_SERVERS', 1)
    both(servers, {('club.example.', 'A'): ['203.0.113.5']})
    assert lookup.ask('club.example', 'A') == [{'203.0.113.5'}]


def test_nothing_is_asked_once_the_time_is_over(servers):
    late = Lookup(0, servers[RESOLVER].port)
    assert late.ask('club.example', 'A') == [] and servers[RESOLVER].asked == []
    with pytest.raises(dns.exception.Timeout):
        late._seconds()
