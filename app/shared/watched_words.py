"""The server's watched words and the automatic tags they make: PeerTube's semantics, in PieFed's terms.

An admin holding 'manage blocklists' keeps lists of words. A post or comment that uses a word of a list is tagged with
the list's name, and one that holds a link with the core tag `external-link`, for a moderator's review: the comments
list of PeerTube's admin filters by them (`autoTagOneOf`). Tagging never hides or refuses anything. The site's blocked
phrases, which refuse content, are a separate list on the federation page and are not read here.

Every word, every list name and every text compared is first put in its one normal form (`normalised_word`,
`normalised_text`): Unicode NFKC, case folded, runs of whitespace as one space, trimmed. A word matches as a whole word
or phrase of the text. Values that cannot be normalised (not a string, empty, too long) are refused, never stored.

The admin page (app.admin.routes) and PeerTube's API (app.peertube.admin) both write through here.
"""
import re
import unicodedata

from app.extensions import db
from app.models import User, WatchedWordList, utcnow

PERMISSION = 'manage blocklists'
CORE_TAGS = ('external-link',)
MAX_LISTS = 100
MAX_WORDS = 500
MAX_LENGTH = 100
_SPACE = re.compile(r'\s+')
_LINK = re.compile(r'https?://\S', re.IGNORECASE)


class WordsRefused(ValueError):
    """Why a list was not written, for the page to flash and the API to answer with a 400 or 409."""

    def __init__(self, message: str, conflict: bool = False):
        super().__init__(message)
        self.conflict = conflict


def normalised_text(raw) -> str:
    """`raw` in the normal form every comparison uses; '' for anything that is not a string."""
    if not isinstance(raw, str):
        return ''
    return _SPACE.sub(' ', unicodedata.normalize('NFKC', raw).casefold()).strip()


def normalised_word(raw) -> str | None:
    """One watched word (or phrase) in its normal form, or None when it cannot be one: not a string, empty, or longer
    than PeerTube allows."""
    word = normalised_text(raw)
    return word if word and len(word) <= MAX_LENGTH else None


def _list_name(raw) -> str:
    """A list's name with its spaces tidied, or WordsRefused: none, too long, or a core tag's."""
    name = _SPACE.sub(' ', unicodedata.normalize('NFKC', raw)).strip() if isinstance(raw, str) else ''
    if not name or len(name) > MAX_LENGTH:
        raise WordsRefused('A list needs a name of 1 to 100 characters')
    if name in CORE_TAGS:
        raise WordsRefused('That name is a core tag', conflict=True)
    return name


def _words(raw) -> list[str]:
    """A list's words in their normal form, each once and sorted, or WordsRefused."""
    if not isinstance(raw, list) or not raw or len(raw) > MAX_WORDS:
        raise WordsRefused('A list needs 1 to 500 words')
    words = [normalised_word(word) for word in raw]
    if any(word is None for word in words):
        raise WordsRefused('Each word is 1 to 100 characters')
    return sorted(set(words))


def _taken(name: str, but: int | None = None) -> bool:
    """Whether a list other than `but` has this name."""
    query = WatchedWordList.query.filter(WatchedWordList.list_name == name)
    if but is not None:
        query = query.filter(WatchedWordList.id != but)
    return db.session.query(query.exists()).scalar()


def create_list(actor: User, name, words) -> WatchedWordList:
    """Make a list of words. WordsRefused for a name or words that cannot be kept, a name taken, or MAX_LISTS reached.
    """
    name, words = _list_name(name), _words(words)
    if WatchedWordList.query.count() >= MAX_LISTS:
        raise WordsRefused('There are 100 lists already')
    if _taken(name):
        raise WordsRefused('A list of that name exists', conflict=True)
    row = WatchedWordList(list_name=name, words=words, created_by=actor.id)
    db.session.add(row)
    db.session.commit()
    return row


def update_list(row: WatchedWordList, name, words) -> None:
    """Rename `row` and replace its words; either may be None to keep it."""
    name = row.list_name if name is None else _list_name(name)
    words = row.words if words is None else _words(words)
    if _taken(name, but=row.id):
        raise WordsRefused('A list of that name exists', conflict=True)
    row.list_name, row.words, row.updated_at = name, words, utcnow()
    db.session.commit()


def delete_list(row: WatchedWordList) -> None:
    """Delete a list; its name stops being a tag at once, as tags are worked out when content is read."""
    db.session.delete(row)
    db.session.commit()


def find_list(list_id) -> WatchedWordList | None:
    """The list `list_id` names, or None for an id nobody holds or that is no id."""
    try:
        list_id = int(list_id)
    except (TypeError, ValueError):
        return None
    return db.session.get(WatchedWordList, list_id) if 0 < list_id <= 2 ** 31 - 1 else None


def lists():
    """Every list by name, as a query."""
    return WatchedWordList.query.order_by(WatchedWordList.list_name)


def available_tags() -> list[dict]:
    """PeerTube's AutomaticTagAvailable: the core tags, then each list's name."""
    return ([{'name': name, 'type': 'core'} for name in CORE_TAGS] +
            [{'name': row.list_name, 'type': 'watched-words-list'} for row in lists()])


def _patterns() -> list[tuple[str, re.Pattern]]:
    """Each list's name with one pattern of its words, longest first, each matched as a whole word or phrase. Read
    from the table on every call, so every process sees a change at once."""
    found = []
    for row in lists():
        alternatives = '|'.join(re.escape(word) for word in sorted(row.words, key=len, reverse=True))
        found.append((row.list_name, re.compile(rf'(?<!\w)(?:{alternatives})(?!\w)')))
    return found


def tagger():
    """`automatic_tags` for many items at once: the lists are read once, here, not once per item."""
    patterns = _patterns()

    def tags(*texts) -> list[str]:
        raw = ' '.join(text for text in texts if isinstance(text, str))
        found = ['external-link'] if _LINK.search(raw) else []
        text = normalised_text(raw)
        return found + [name for name, pattern in patterns if pattern.search(text)]
    return tags


def automatic_tags(*texts) -> list[str]:
    """The automatic tags of content whose texts are `texts` (a title, a body, a url): `external-link` for a link,
    and the name of each list one of whose words it uses, in that order."""
    return tagger()(*texts)
