"""The country of an IP address, from a local MaxMind-format (.mmdb) country database.

No address leaves the server: the database is a file the operator keeps current (GEOIP_COUNTRY_DB), such as DB-IP's
free "IP to Country Lite" or MaxMind's GeoLite2 Country. A file replaced in place is opened again on the next lookup.
Without one, or for an address it does not list, the country is unknown and the answer is ''.
"""
from __future__ import annotations

import ipaddress
import os
import threading

import maxminddb
from flask import current_app

_lock = threading.Lock()
_readers: dict[str, tuple[tuple, object]] = {}


def _identity(path: str) -> tuple | None:
    """What changes when the file is replaced or rewritten; None when there is no file."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_ino, status.st_mtime_ns, status.st_size


def _reader(path: str):
    """The open database at `path`, or None when it cannot be opened (logged once per version of the file). A file
    replaced since it was opened (the operator's monthly update renames a new one into place) is opened again."""
    identity = _identity(path)
    with _lock:
        held = _readers.get(path)
        if held is not None and held[0] == identity:
            return held[1]
        # A replaced reader is not closed here: another thread may be reading it. Dropped, it is closed when collected.
        try:
            reader = maxminddb.open_database(path)
        except (OSError, ValueError, maxminddb.InvalidDatabaseError) as error:
            current_app.logger.warning(f'GeoIP country database {path} cannot be opened: {error}')
            reader = None
        _readers[path] = (identity, reader)
        return reader


def reset() -> None:
    """Close and forget the open databases (for tests, and to read a file afresh)."""
    with _lock:
        for _identity_, reader in _readers.values():
            if reader is not None:
                reader.close()
        _readers.clear()


def country_of_ip(ip: str | None) -> str:
    """The two-letter ISO code of the country `ip` is in, upper case; '' when it is unknown."""
    path = current_app.config.get('GEOIP_COUNTRY_DB') or ''
    if not path or not ip:
        return ''
    try:
        address = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ''
    if not address.is_global:   # a private or reserved address is in no country
        return ''
    reader = _reader(path)
    if reader is None:
        return ''
    try:
        record = reader.get(str(address))
    except (ValueError, maxminddb.InvalidDatabaseError) as error:
        current_app.logger.warning(f'GeoIP lookup failed: {error}')
        return ''
    if not isinstance(record, dict):
        return ''
    country = record.get('country')
    code = country.get('iso_code') if isinstance(country, dict) else None
    return code.upper() if isinstance(code, str) and len(code) == 2 else ''
