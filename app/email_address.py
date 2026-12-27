"""The one normaliser of an e-mail address and an IP address, for every comparison of one with a block
(app.shared.sign_up_blocks, app.models.email_refused, app.utils.user_ip_banned) and for the forms stored beside them
(`User.email_domain`, `User.email_canonical_hash`, `IpBan.ip`). Pure functions: nothing here reads the database or the
request, so the model layer and the migrations can use them.

- A domain is compared in its IDNA2008 ASCII form (UTS-46 mapping, non-transitional: `idna`), lower case, without a
  trailing dot, so `bücher.example` and `xn--bcher-kva.example` are one.
- At sign-up a domain must also read the same under IDNA2003 (Python's codec): a deviation character (ß, ς, ZWJ,
  ZWNJ), which the two map differently, could name two hosts, so it is refused (`sign_up_domain`).
- An address already held that does not parse strictly is still given a domain (`stored_domain`, leniently: lower
  case, stripped, trailing dot off), so a block of it or a domain above it still meets it: nothing fails open.
- The canonical address, as Mastodon's: lower case, dots and anything after a `+` taken out of the local part.
- An IP as `ipaddress` writes it, an IPv4 address mapped into IPv6 as the IPv4 address it is."""
import hashlib
import ipaddress
import re

import idna

_LABEL = re.compile(r'(?!-)[a-z0-9-]{1,63}(?<!-)')


def normalised_domain(raw) -> str | None:
    """One domain of two labels or more in its IDNA2008 ASCII form, lower case; None for anything else."""
    if not isinstance(raw, str):
        return None
    domain = raw.strip().rstrip('.')
    try:
        domain = idna.encode(domain, uts46=True, transitional=False).decode('ascii').lower()
    except (idna.IDNAError, UnicodeError, ValueError):
        return None
    labels = domain.split('.')
    if len(labels) < 2 or len(domain) > 253 or not all(_LABEL.fullmatch(label) for label in labels):
        return None
    return domain


def _parts(address) -> tuple[str, str] | None:
    """The text before and after the one `@`, or None when there is not exactly one, or a side is empty."""
    if not isinstance(address, str) or address.count('@') != 1:
        return None
    local, domain = address.strip().split('@')
    return (local, domain) if local and domain.strip() else None


def split_address(address) -> tuple[str, str] | None:
    """(local part in lower case, normalised domain), or None for no address or a domain that cannot be read."""
    parts = _parts(address)
    domain = normalised_domain(parts[1]) if parts else None
    return (parts[0].lower(), domain) if domain else None


def sign_up_domain(address) -> str | None:
    """The domain of an address offered at sign-up or as a new address, or None to refuse it: one that does not
    parse, or whose IDNA2003 form differs from its IDNA2008 one (a deviation character)."""
    parts = split_address(address)
    if parts is None:
        return None
    try:
        older = _parts(address)[1].strip().rstrip('.').encode('idna').decode('ascii').lower()
    except UnicodeError:
        return None
    return parts[1] if older == parts[1] else None


def stored_domain(address) -> str | None:
    """The domain kept for an address held: its normal form, or, for one that does not parse, its lenient form (lower
    case, stripped, no trailing dot); None only for no address at all."""
    if not isinstance(address, str) or '@' not in address:
        return None
    parts = split_address(address)
    if parts is not None:
        return parts[1]
    lenient = address.rsplit('@', 1)[1].strip().lower().rstrip('.')
    return lenient or None


def canonical_email(address) -> str | None:
    """The address every spelling of `address` reaches, as Mastodon canonicalises it, at its kept domain; None for no
    address."""
    domain = stored_domain(address)
    if domain is None:
        return None
    local = address.rsplit('@', 1)[0].strip().lower().split('+', 1)[0].replace('.', '')
    return f'{local}@{domain}' if local else None


def canonical_hash(address) -> str | None:
    """The hash of the canonical address, which is what a block of one address is stored and compared as; None for no
    address.
    """
    canonical = canonical_email(address)
    return hashlib.sha256(canonical.encode()).hexdigest() if canonical else None


def domain_and_parents(domain: str) -> list[str]:
    """`domain` and every domain above it, so that a block of a parent domain is found from the address's own."""
    labels = domain.split('.')
    return ['.'.join(labels[index:]) for index in range(len(labels))]


def normalised_ip(raw) -> str | None:
    """One address, from `192.0.2.7`, `192.0.2.7/32`, an IPv4-mapped IPv6 address or any IPv6 spelling; None for
    anything else (a wider range: an IP ban matches one address)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        network = ipaddress.ip_network(raw.strip(), strict=False)
    except ValueError:
        return None
    if network.num_addresses != 1:
        return None
    address = network.network_address
    mapped = getattr(address, 'ipv4_mapped', None)
    return str(mapped if mapped is not None else address)
