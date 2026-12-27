"""CLI commands that fetch lists and feeds: bodies that are properly over get_request's default 1 MiB cap are fetched
under a bigger one, and init-db stores the block lists' hosts cleanly.
"""
from datetime import timedelta
from unittest.mock import Mock, mock_open, patch

import pytest

from app import cli, db
from app.models import RssFeed, utcnow
from app.capped_fetch import DOMAIN_LIST_MAX_BYTES, DOMAIN_LIST_MAX_SECONDS, LEMMYVERSE_MAX_BYTES, \
    LEMMYVERSE_MAX_SECONDS, MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS
from tests.factories import make_community, make_instance, make_site, make_user


@pytest.fixture
def commands(app, db_session):
    cli.register(app)  # pyfedi.py registers the commands; the test app has none
    return app.test_cli_runner()


def test_the_lemmyverse_list_is_fetched_under_its_own_bigger_cap(commands):
    fetch = Mock(side_effect=[Mock(json=Mock(return_value=[])), Mock(status_code=404)])

    with patch('app.cli.get_request', fetch), patch('app.cli.ensure_directory_exists'), \
            patch('app.cli.open', mock_open(), create=True):
        result = commands.invoke(args=['populate_community_search'])

    assert result.exception is None, result.exception
    assert fetch.call_args_list[0].args == ('https://data.lemmyverse.net/data/community.full.json',)
    assert fetch.call_args_list[0].kwargs == {'max_bytes': LEMMYVERSE_MAX_BYTES,
                                              'max_seconds': LEMMYVERSE_MAX_SECONDS, 'retry': True}
    # the disposable-email list is over the default cap too
    assert fetch.call_args_list[1].kwargs == {'max_bytes': DOMAIN_LIST_MAX_BYTES,
                                              'max_seconds': DOMAIN_LIST_MAX_SECONDS, 'retry': True}


def test_a_feed_and_its_redirect_are_fetched_under_the_media_cap(commands):
    instance = make_instance('test.piefed.local', software='piefed')
    make_site()
    make_user(instance, 'feed_bot', local=True, with_keys=True)
    community = make_community('news')
    db.session.add(RssFeed(community_id=community.id, title='feed', url='https://feeds.example/rss',
                           check_frequency=60, next_check=utcnow() - timedelta(minutes=1)))
    db.session.commit()
    fetch = Mock(side_effect=[Mock(status_code=302, headers={'Location': 'https://feeds.example/moved'}),
                              Mock(status_code=404)])

    with patch('app.cli.get_request', fetch):
        result = commands.invoke(args=['rss-feeds'])

    assert result.exception is None, result.exception
    assert [call.args for call in fetch.call_args_list] == [('https://feeds.example/rss',),
                                                            ('https://feeds.example/moved',)]
    assert all(call.kwargs == {'max_bytes': MEDIA_MAX_BYTES, 'max_seconds': MEDIA_MAX_SECONDS, 'retry': True}
               for call in fetch.call_args_list)
    assert (MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS) == (10 * 1024 * 1024, 30)


def test_init_db_stores_the_block_lists_hosts_in_one_spelling(commands):
    """instance_banned and the Domain lookups compare canonical_host's spelling, so an IPv6 literal stored as given
    would never match. The database is a stand-in, because init-db drops every table; what is checked is what it adds.
    """
    from unittest.mock import MagicMock

    from app.models import BannedInstances, Domain

    fake_db = MagicMock()
    fake_db.inspect.return_value.get_table_names.return_value = ['alembic_version']
    fake_db.session.execute.return_value.fetchone.return_value = ('UTF8',)
    with patch('app.cli.db', fake_db), \
            patch('app.cli.retrieve_block_list', return_value='[0:0::1]\nbad.example\n'), \
            patch('app.cli.retrieve_peertube_block_list', return_value='[2001:db8:0::5]\ntube.example'):
        result = commands.invoke(args=['init-db', '--interactive', 'no'])

    assert result.exception is None, result.exception
    added = [call.args[0] for call in fake_db.session.add.call_args_list]
    assert [row.name for row in added if isinstance(row, Domain)] == ['::1', 'bad.example', '2001:db8::5',
                                                                      'tube.example']
    assert [row.domain for row in added if isinstance(row, BannedInstances)][-2:] == ['2001:db8::5', 'tube.example']


def test_init_db_skips_the_block_lists_blank_lines(commands):
    """No-QAnon's list ends in a newline, which would otherwise become a banned domain named ''."""
    from unittest.mock import MagicMock

    from app.models import BannedInstances, Domain

    fake_db = MagicMock()
    fake_db.inspect.return_value.get_table_names.return_value = ['alembic_version']
    fake_db.session.execute.return_value.fetchone.return_value = ('UTF8',)
    with patch('app.cli.db', fake_db), \
            patch('app.cli.retrieve_block_list', return_value='\nbad.example\n \t\nworse.example\n\n'), \
            patch('app.cli.retrieve_peertube_block_list', return_value='tube.example\n  \n\nbad.example'):
        result = commands.invoke(args=['init-db', '--interactive', 'no'])

    assert result.exception is None, result.exception
    added = [call.args[0] for call in fake_db.session.add.call_args_list]
    assert [row.name for row in added if isinstance(row, Domain)] == ['bad.example', 'worse.example',
                                                                      'tube.example']
    banned = [row.domain for row in added if isinstance(row, BannedInstances)]
    assert '' not in banned
    assert banned[-2:] == ['tube.example', 'bad.example']


def test_init_db_adds_each_host_once(commands):
    """The lists overlap, and domain.name is not unique. /domains/banned unbans by row id, so a second row
    would leave the domain banned.
    """
    from unittest.mock import MagicMock

    from app.models import BannedInstances, Domain

    fake_db = MagicMock()
    fake_db.inspect.return_value.get_table_names.return_value = ['alembic_version']
    fake_db.session.execute.return_value.fetchone.return_value = ('UTF8',)
    with patch('app.cli.db', fake_db), \
            patch('app.cli.retrieve_block_list', return_value='bad.example\n[0:0::1]\nbad.example\n::1\n'), \
            patch('app.cli.retrieve_peertube_block_list',
                  return_value='tube.example\nbad.example\n[::1]\ngab.com\ntube.example'):
        result = commands.invoke(args=['init-db', '--interactive', 'no'])

    assert result.exception is None, result.exception
    added = [call.args[0] for call in fake_db.session.add.call_args_list]
    assert [row.name for row in added if isinstance(row, Domain)] == ['bad.example', '::1', 'tube.example',
                                                                      'gab.com']
    banned = [row.domain for row in added if isinstance(row, BannedInstances)]
    assert len(banned) == len(set(banned))
    assert banned.count('gab.com') == 1  # on the built-in list and Peertube Isolation
    assert banned[-3:] == ['tube.example', 'bad.example', '::1']
