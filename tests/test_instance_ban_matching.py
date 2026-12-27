"""Which hosts a ban matches: wildcard bans, a trailing dot, and an absent domain (`instance_banned`, `instance_allowed`
and `inbox_domain` in app/utils.py).

`instance_banned` guards both what the inbox accepts and what is delivered, so a mistake here means federating with a
server that was banned, or refusing one that was not.
"""
import pytest

from app import cache, db
from app.models import AllowedInstances, BannedInstances
from app.utils import inbox_domain, instance_allowed, instance_banned

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture(autouse=True)
def no_memoized_answers():
    """Both lookups are cached, so an answer from one test could hide the rows of the next."""
    cache.clear()
    yield
    cache.clear()


def _ban(domain):
    db.session.add(BannedInstances(domain=domain))
    db.session.commit()
    cache.clear()


def test_a_wildcard_ban_matches_one_letter_or_digit(no_memoized_answers, app, db_session):
    """Mastodon publishes bans with letters replaced by `*`, one for each hidden character."""
    _ban('ev*l.com')

    assert instance_banned('evil.com') is True
    assert instance_banned('evXl.com') is True
    assert instance_banned('ev4l.com') is True
    assert instance_banned('evl.com') is False, 'a * must match exactly one character'


def test_a_wildcard_matches_only_a_letter_or_digit(no_memoized_answers, app,
                                                   db_session):
    """A name with a dot or a hyphen in that place belongs to somebody else."""
    _ban('ev*l.com')

    assert instance_banned('evil.com') is True
    assert instance_banned('ev-l.com') is False
    assert instance_banned('ev.l.com') is False
    assert instance_banned('ev_l.com') is False


def test_a_wildcard_ban_is_anchored_at_both_ends(no_memoized_answers, app,
                                                 db_session):
    """`re.match` anchors only the start, so the end needs a `$` of its own."""
    _ban('ev*l.com')

    assert instance_banned('evil.com') is True
    assert instance_banned('evil.com.attacker.example') is False
    assert instance_banned('prefix.evil.com') is False


@pytest.mark.parametrize('absent', [None, ''])
def test_an_absent_domain_is_refused(no_memoized_answers, app, db_session,
                                     absent):
    """`inbox_domain` returns '' for an address it cannot parse, and the peer chooses the address. Allowing that would
    let a banned server avoid its ban with a malformed actor id.
    """
    assert instance_banned(absent) is True


def test_a_dot_in_a_wildcard_ban_is_literal(no_memoized_answers, app, db_session):
    _ban('ev*l.com')

    assert instance_banned('evilXcom') is False, (
        "the '.' in a wildcard ban must be literal, not a regex metacharacter")


def test_a_wildcard_ban_holding_a_metacharacter_does_not_break_federation(
        no_memoized_answers, app, db_session):
    """The ban is turned into a regular expression. One that did not compile would raise for every activity and every
    delivery.
    """
    _ban('ev*l.co(m')

    assert instance_banned('good.com') is False
    assert instance_banned('evXl.co(m') is True


@pytest.mark.parametrize('pattern', ['ev*l.co(m', 'ev*l.com[', 'ev*l.com+',
                                     'ev*l.com)', 'ev*l.co{2}m'])
def test_no_wildcard_pattern_can_raise(no_memoized_answers, app, db_session,
                                       pattern):
    _ban(pattern)

    assert instance_banned('unrelated.example') is False


def test_a_ban_without_a_wildcard_never_reaches_the_regex_path(
        no_memoized_answers, app, db_session):
    _ban('evil.com[')

    assert instance_banned('unrelated.example') is False
    assert instance_banned('evil.com[') is True


@pytest.mark.parametrize('presented', [
    'evil.com',
    'evil.com.',
    'EVIL.COM.',
    'https://evil.com./users/someone',
    'https://EVIL.COM./inbox',
    'https://evil.com.:443/inbox',
])
def test_a_banned_instance_cannot_re_federate_by_adding_a_dot(
        no_memoized_answers, app, db_session, presented):
    """`evil.com.` is the fully qualified form of `evil.com`, and DNS resolves both to the same server."""
    _ban('evil.com')

    assert instance_banned(presented) is True


def test_the_allowlist_normalises_the_same_way(no_memoized_answers, app, db_session):
    db.session.add(AllowedInstances(domain='good.com'))
    db.session.commit()
    cache.clear()

    assert instance_allowed('good.com') is True
    assert instance_allowed('good.com.') is True
    assert instance_allowed('GOOD.COM.') is True
    assert instance_allowed('elsewhere.com') is False


@pytest.mark.parametrize('given, expected', [
    ('evil.com', 'evil.com'),
    ('evil.com.', 'evil.com'),
    ('EVIL.COM.', 'evil.com'),
    ('https://evil.com./inbox', 'evil.com'),
    ('https://evil.com.:8443/inbox', 'evil.com'),
    ('evil.com..', 'evil.com'),
    ('.', ''),
    ('', ''),
])
def test_inbox_domain_normalises_the_trailing_dot(given, expected):
    """A lone '.' becomes '', which `instance_banned` refuses."""
    assert inbox_domain(given) == expected
