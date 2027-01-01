"""What a zone's own name servers say about a name, each asked for itself, so that a change is seen at once and not
after the record's TTL.

The name servers are chosen by whoever holds the name, so they are strangers: one with an address this instance does not
fetch from is never asked, and the servers, the steps and the time are bounded. This module knows nothing of domains
hosted here: app.domain_check says what the answers mean.
"""
import ipaddress
from time import monotonic
from typing import NamedTuple

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rcode
import dns.rdatatype
import dns.resolver

from app.pinned_http import is_refused_address

MAX_SERVERS = 8
MAX_STEPS = 8   # CNAMEs out of a zone, and delegations the resolver had not heard of
QUERY_SECONDS = 3


class Zone(NamedTuple):
    """A zone's top name, and one address of each of its name servers."""
    apex: dns.name.Name
    servers: tuple[str, ...]


def _text(record) -> str:
    """A record's value: an address as `ipaddress` writes it, a TXT record's strings joined, a CAA record as its tag and
    value."""
    if record.rdtype in (dns.rdatatype.A, dns.rdatatype.AAAA):
        return str(ipaddress.ip_address(record.address))
    if record.rdtype == dns.rdatatype.TXT:
        return b''.join(record.strings).decode('utf-8', 'replace')
    return f'{record.tag.decode("ascii", "replace")} {record.value.decode("utf-8", "replace")}'


class Lookup:
    """The questions asked about one domain in one check, within `seconds` altogether. It remembers each name's zone, and
    a server that did not answer is not asked again. Make a new one for the next check."""

    def __init__(self, seconds: float, port: int = 53):
        self._ends = monotonic() + seconds
        self._port = port
        self._resolver = dns.resolver.Resolver()
        self._zones: dict[dns.name.Name, Zone | None] = {}
        self._silent: set[str] = set()

    def ask(self, name: str, *kinds: str) -> list[frozenset[str]]:
        """What each server of the name's zone that answered has there, for all `kinds` together (A, AAAA, CAA, TXT).
        Nothing for a name that does not exist. An empty list when no server answered."""
        return self._ask(dns.name.from_text(name), kinds, 0)

    def is_apex(self, name: str) -> bool | None:
        """Whether the name is the top of a zone, None when that could not be found out."""
        zone = self._zone(dns.name.from_text(name))
        return None if zone is None else zone.apex == dns.name.from_text(name)

    def _seconds(self) -> float:
        """How long one query may take. Raises dns.exception.Timeout once no time is left."""
        left = self._ends - monotonic()
        if left <= 0:
            raise dns.exception.Timeout
        return min(left, QUERY_SECONDS)

    def _zone(self, name: dns.name.Name) -> Zone | None:
        """The zone the name is in, as the resolver knows it, or None."""
        if name not in self._zones:
            try:
                apex = dns.resolver.zone_for_name(name, resolver=self._resolver, lifetime=self._seconds())
                hosts = self._resolver.resolve(apex, 'NS', lifetime=self._seconds())
                self._zones[name] = Zone(apex, self._addresses(host.target for host in hosts))
            except dns.exception.DNSException:
                self._zones[name] = None
        return self._zones[name]

    def _addresses(self, hosts) -> tuple[str, ...]:
        """One address for each of the first MAX_SERVERS name servers that has one we may ask, IPv4 where there is one."""
        found = []
        for host in sorted(hosts)[:MAX_SERVERS]:
            for kind in ('A', 'AAAA'):
                try:
                    records = self._resolver.resolve(host, kind, lifetime=self._seconds())
                except dns.exception.DNSException:
                    continue
                allowed = [record.address for record in records
                           if not is_refused_address(ipaddress.ip_address(record.address))]
                if allowed:
                    found.append(allowed[0])
                    break
        return tuple(dict.fromkeys(found))

    def _reply(self, server: str, name: dns.name.Name, kind: str) -> dns.message.Message | None:
        """One server's reply, or None when it gave none that says anything."""
        if server in self._silent:
            return None
        try:
            query = dns.message.make_query(name, kind, use_edns=0, flags=0)
            reply, _tcp = dns.query.udp_with_fallback(query, server, timeout=self._seconds(), port=self._port,
                                                      ignore_unexpected=True)
        except (dns.exception.DNSException, OSError, EOFError):
            self._silent.add(server)
            return None
        return reply if reply.rcode() in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN) else None

    def _delegation(self, reply: dns.message.Message, zone: Zone, name: dns.name.Name) -> Zone | None:
        """The zone below `zone` that the reply refers us to for `name`. A resolver goes on saying for a while that a
        name registered a moment ago does not exist, and then only its parent's servers know it."""
        for records in reply.authority:
            if records.rdtype == dns.rdatatype.NS and name.is_subdomain(records.name) and \
                    records.name != zone.apex and records.name.is_subdomain(zone.apex):
                return Zone(records.name, self._addresses(record.target for record in records))
        return None

    def _read(self, server: str, zone: Zone, name: dns.name.Name,
              kinds: tuple[str, ...]) -> frozenset[str] | dns.name.Name | Zone | None:
        """What one server has for the name; the name to ask about instead, where a CNAME leaves the zone; the zone to
        ask instead; or None when it did not answer."""
        values = set()
        for kind in kinds:
            reply = self._reply(server, name, kind)
            if reply is None:
                return None
            if not reply.flags & dns.flags.AA:
                return self._delegation(reply, zone, name)
            try:
                chain = reply.resolve_chaining()
            except dns.exception.DNSException:
                return None
            if chain.answer is not None:
                values.update(_text(record) for record in chain.answer)
            elif not chain.canonical_name.is_subdomain(zone.apex):
                return chain.canonical_name
        return frozenset(values)

    def _ask(self, name: dns.name.Name, kinds: tuple[str, ...], steps: int) -> list[frozenset[str]]:
        """`ask`, after `steps` CNAMEs and delegations."""
        zone = self._zone(name)
        if zone is None or steps > MAX_STEPS:
            return []
        answers, elsewhere = [], set()
        for server in zone.servers:
            said = self._read(server, zone, name, kinds)
            if isinstance(said, Zone):
                self._zones[name] = said
                return self._ask(name, kinds, steps + 1)
            if isinstance(said, dns.name.Name):
                elsewhere.add(said)
            elif said is not None:
                answers.append(said)
        for target in sorted(elsewhere):
            answers += self._ask(target, kinds, steps + 1)
        return answers
