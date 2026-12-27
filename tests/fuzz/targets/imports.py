"""Property checks for the files people upload to import: a settings export, a Mastodon follows CSV, a ban list.

The first two drive outbound work on a user's behalf; the third, an admin's, writes the instance's bans. These are
the parse steps alone, before any lookup, so there is no database and no network.
"""

import csv
import ipaddress
import json

from app.admin.util import ban_list_entries
from app.constants import IMPORT_MAX_ENTRIES
from app.instance.util import is_fedi_handle, mastodon_csv_handles
from app.user.routes import import_entries, import_note_text, settings_import_contents
from tests.fuzz.targets._target import Target

# A longer input says nothing a shorter one does not.
MAX_INPUT = 64 * 1024

# Every key import_settings_task reads
SETTINGS_KEYS = ('followed_communities', 'blocked_communities', 'blocked_users', 'user_notes', 'blocked_instances',
                 'followed_users', 'saved_posts', 'saved_comments')


def well_formed_entry(key: str, entry) -> bool:
    """Whether `entry` has the shape the task uses an entry of `key` as."""
    if key == 'user_notes':
        if not isinstance(entry, dict) or not isinstance(entry.get('target'), str):
            return False
        text = entry['note'] if 'note' in entry else entry.get('body')
        return isinstance(text, str) and import_note_text(entry) is text
    return isinstance(entry, str)


def _reference_contents(data: bytes) -> dict:
    """An independent reading of the file: its JSON object, or an empty one."""
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def check_settings_import(data: bytes) -> None:
    """Whatever the bytes, the task gets capped lists of well-formed entries, in file order."""
    data = data[:MAX_INPUT]
    contents = settings_import_contents(data)
    assert isinstance(contents, dict), f'settings_import_contents gave a {type(contents).__name__}'

    assert list(contents) == list(_reference_contents(data)), 'a JSON object was not read as itself'
    for key in SETTINGS_KEYS:
        entries = import_entries(contents, key)
        assert isinstance(entries, list), f'{key}: {type(entries).__name__}'
        raw = contents.get(key)
        listed = raw[:IMPORT_MAX_ENTRIES] if isinstance(raw, list) else []
        assert entries == [entry for entry in listed if well_formed_entry(key, entry)], (
            f'{key}: {entries!r:.300} from {raw!r:.300}')


def check_mastodon_csv(data: bytes) -> None:
    """Every handle is a valid fediverse handle made of the file's own characters; csv.Error is the one refusal."""
    data = data[:MAX_INPUT]
    try:
        handles = mastodon_csv_handles(data)
    except csv.Error:
        return
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        text = data.decode('latin-1')
    characters = set(text)
    rows = text.count('\n') + text.count('\r') + 1
    assert len(handles) <= rows, f'{len(handles)} handles out of at most {rows} rows'
    for handle in handles:
        assert isinstance(handle, str) and is_fedi_handle(handle), f'{handle!r} is not a fediverse handle'
        # A field's quoting is gone from the handle, so it need not appear in the text as one run.
        assert set(handle) <= characters, f'{handle!r} holds characters the file does not'


BAN_LIST_NAME_SECTIONS = ('allowed_instances', 'banned_instances', 'banned_domains', 'banned_users')
BAN_LIST_HOST_SECTIONS = ('allowed_instances', 'banned_instances', 'banned_domains')


def _one_spelling(host: str) -> str:
    """An IPv6 literal's compressed spelling without brackets, the one ban lookups compare; anything else unchanged."""
    literal = host[1:-1] if host[:1] == '[' and host[-1:] == ']' else host
    try:
        return ipaddress.IPv6Address(literal).compressed
    except ValueError:
        return host


def _ban_list_name(entry) -> bool:
    """Whether `entry` fits a ban list's name column."""
    return isinstance(entry, str) and 1 <= len(entry) <= 255


def check_ban_list(data: bytes) -> None:
    """The entries are the file's own well-formed ones, or None when the file is not a UTF-8 JSON object."""
    data = data[:MAX_INPUT]
    entries = ban_list_entries(data)
    try:
        value = json.loads(data.decode('utf-8'))
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        value = None
    if not isinstance(value, dict):
        assert entries is None, f'{entries!r:.300} out of a file that is not a JSON object'
        return
    assert isinstance(entries, dict) and set(entries) == {*BAN_LIST_NAME_SECTIONS, 'banned_tags'}, f'{entries!r:.300}'
    for key in BAN_LIST_NAME_SECTIONS:
        raw = value.get(key)
        listed = raw if isinstance(raw, list) else []
        expected = [entry for entry in listed if _ban_list_name(entry)]
        if key in BAN_LIST_HOST_SECTIONS:
            expected = [_one_spelling(entry) for entry in expected]
        assert entries[key] == expected, f'{key}: {entries[key]!r:.300}'
    raw = value.get('banned_tags')
    listed = raw if isinstance(raw, list) else []
    expected = [{'name': tag['name'], 'display_as': tag.get('display_as')} for tag in listed
                if isinstance(tag, dict) and _ban_list_name(tag.get('name'))
                and (tag.get('display_as') is None or _ban_list_name(tag.get('display_as')))]
    assert entries['banned_tags'] == expected, f'banned_tags: {entries["banned_tags"]!r:.300}'


TARGETS = [
    Target(name='settings_import', check=check_settings_import, surface='imports', budget_ms=None, needs_app=False),
    Target(name='mastodon_csv', check=check_mastodon_csv, surface='imports', budget_ms=None, needs_app=False),
    Target(name='ban_list', check=check_ban_list, surface='imports', budget_ms=None, needs_app=False),
]
