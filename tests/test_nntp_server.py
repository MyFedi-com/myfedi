"""PieFedNNTPServer (app/nntp/server.py): a user name holding NUL is refused as a failed login, an article carries the
headers RFC 5536 makes mandatory, and OVER's fields are the ones LIST OVERVIEW.FMT names.

The connection handler catches NNTPAuthenticationError around auth_user and nothing else, so any other exception
out of it drops the connection without a reply.
"""

import datetime
from types import SimpleNamespace

import pytest

from app.nntp.nntpserver import NNTPAuthenticationError
from app.nntp.server import PieFedNNTPServer, _post_to_info, _reply_to_info


@pytest.mark.parametrize('user', ['a\x00b', '\x00'])
def test_a_user_name_holding_nul_is_refused_as_a_failed_login(app, user):
    """psycopg2 raises ValueError for a NUL in a string, and anybody who can reach the port may send one before logging
    in.
    """
    with pytest.raises(NNTPAuthenticationError):
        PieFedNNTPServer.auth_user(SimpleNamespace(_app=app), user, 'secret')


def test_a_user_name_without_nul_still_reaches_the_account_lookup(app):
    with pytest.raises(NNTPAuthenticationError, match='Invalid username or password'):
        PieFedNNTPServer.auth_user(SimpleNamespace(_app=app), 'nobody-by-this-name', 'secret')


def _a_post():
    community = SimpleNamespace(name='cats', ap_domain=None)
    author = SimpleNamespace(user_name='alice', ap_domain=None)
    return SimpleNamespace(id=7, title='Hello', community=community, author=author, url=None, type=1, image=None,
                           body='words', posted_at=datetime.datetime(2026, 1, 2, 3, 4, 5), created_at=None)


def _a_reply():
    community = SimpleNamespace(name='cats', ap_domain=None)
    author = SimpleNamespace(user_name='bob', ap_domain='remote.example')
    return SimpleNamespace(id=9, post_id=7, parent_id=None, post=None, community=community, author=author,
                           body='a reply', posted_at=datetime.datetime(2026, 1, 2, 3, 4, 5), created_at=None)


@pytest.mark.parametrize('info', [lambda: _post_to_info(_a_post(), 'piefed.example', 1),
                                  lambda: _reply_to_info(_a_reply(), 'piefed.example', 2)])
def test_an_article_carries_every_header_rfc_5536_makes_mandatory(info):
    """RFC 5536 §3.1: Date, From, Message-ID, Newsgroups, Path and Subject. The handler sends From, Subject, Date and
    Message-ID itself and the rest from the article's headers.
    """
    headers = info().headers
    assert headers['Newsgroups'] == 'local.cats'
    # §3.1.5: the path-identity of the server the article entered by, then a tail-entry; not-for-mail, as servers
    # that originate articles commonly write it
    assert headers['Path'] == 'piefed.example!not-for-mail'


@pytest.mark.parametrize('info', [lambda: _post_to_info(_a_post(), 'piefed.example', 1),
                                  lambda: _reply_to_info(_a_reply(), 'piefed.example', 2)])
def test_the_overview_has_exactly_the_fields_list_overview_fmt_names(info):
    """RFC 3977 §8.3.2: OVER's fields are those of LIST OVERVIEW.FMT, in its order; each extra one `Name: value`."""
    article = info()
    fields = article.overview(PieFedNNTPServer.overview_format).split('\t')
    assert len(fields) == 1 + len(PieFedNNTPServer.overview_format)
    for entry, field in zip(PieFedNNTPServer.overview_format[7:], fields[8:]):
        name = entry.removesuffix(':full')
        assert entry.endswith(':full') and field == f'{name}: {article.headers[name]}'
