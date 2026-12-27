"""The FediTest Mastodon driver the conformance run uses (interop/conformance/feditest/nodedrivers/mastodon_text.py). It
is the stock MastodonSaasNodeDriver with two answers fixed: a note's text instead of its HTML, and a follow asked about
from the leader's side. The Mastodon API client is replaced with a recorder, so no Mastodon is needed.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import feditest
import pytest
from feditest.nodedrivers import DefaultAccountManager
from feditest.nodedrivers.mastodon import MastodonOAuthTokenAccount, NodeWithMastodonApiConfiguration

NODEDRIVERS = Path(__file__).resolve().parent.parent / 'interop' / 'conformance' / 'feditest' / 'nodedrivers'
HOST = 'mastodon.test'
BOB = f'acct:bob@{HOST}'
ALICE = 'acct:alice@piefed.test'
NOTE = 'https://piefed.test/post/9'


def driver_module():
    """The driver's module. The drivers are loaded as the runner loads them, once per process (see
    tests/test_piefed_node_driver.py).
    """
    if 'mastodon_text.MastodonTextNodeDriver' not in feditest.all_node_drivers:
        feditest.load_node_drivers_from([str(NODEDRIVERS)])
    return sys.modules['mastodon_text']


class Client:
    """The Mastodon API client of the account the node acts as, as a recorder answering canned values."""

    def __init__(self, content=None, follows=True):
        self.calls, self.content, self.follows = [], content, follows

    def actor_is_following_actor(self, leader):
        self.calls.append(('following', leader))
        return self.follows

    def actor_is_followed_by_actor(self, follower):
        self.calls.append(('followed_by', follower))
        return self.follows

    def actor_has_received_object(self, object_uri):
        self.calls.append(('received', object_uri))
        return None if self.content is None else {'content': self.content}

    def note_dict(self, note_uri):
        self.calls.append(('note', note_uri))
        return None if self.content is None else {'content': self.content}

    def account_dict(self):
        return {'uri': f'https://{HOST}/users/bob', 'url': f'https://{HOST}/@bob'}


@pytest.fixture
def mastodon(monkeypatch):
    """The provisioned node with its recorder: `client` holds the calls and the canned answers, and `asked` the accounts
    a client was asked for.
    """
    module = driver_module()
    driver = module.MastodonTextNodeDriver()
    accounts = DefaultAccountManager([MastodonOAuthTokenAccount(None, 'bob', 'token')], [])
    config = NodeWithMastodonApiConfiguration(node_driver=driver, app='Mastodon', app_version=None, hostname=HOST)
    node = driver._provision_node('node', config, accounts)
    client = Client()
    asked = []

    def client_for(actor_acct_uri):
        asked.append(actor_acct_uri)
        return client
    monkeypatch.setattr(node, '_get_mastodon_client_by_actor_acct_uri', client_for)
    return SimpleNamespace(module=module, node=node, client=client, asked=asked)


def test_the_driver_provisions_the_fixed_node(mastodon):
    assert isinstance(mastodon.node, mastodon.module.MastodonTextNode)


def test_a_follower_on_another_node_is_answered_from_the_leaders_followers(mastodon):
    """The conformance run asks the Mastodon node whether the PieFed account follows the Mastodon one, which only the
    leader's side can answer.
    """
    assert mastodon.node.actor_is_following_actor(ALICE, BOB) is True
    assert mastodon.asked == [BOB]
    assert mastodon.client.calls == [('followed_by', ALICE)]


def test_no_follow_is_answered_as_none(mastodon):
    mastodon.client.follows = False
    assert mastodon.node.actor_is_following_actor(ALICE, BOB) is False


def test_a_follower_on_this_node_is_asked_as_the_stock_driver_asks(mastodon):
    assert mastodon.node.actor_is_following_actor(BOB, ALICE) is True
    assert mastodon.asked == [BOB]
    assert mastodon.client.calls == [('following', ALICE)]


def test_neither_account_on_this_node_is_asked_as_the_stock_driver_asks(mastodon):
    mastodon.node.actor_is_following_actor('acct:bob@piefed.test', 'acct:carol@elsewhere.test')
    assert mastodon.client.calls == [('following', 'acct:carol@elsewhere.test')]


def test_a_lookalike_host_is_not_this_node(mastodon):
    """The stock lookup matches the userid alone; the fixed node matches the host too."""
    assert mastodon.node._holds(BOB)
    assert not mastodon.node._holds(f'acct:bob@{HOST}.evil')
    assert not mastodon.node._holds(f'acct:bob@evil.{HOST}')


def test_a_received_note_is_its_text_without_the_readers_mention(mastodon):
    mastodon.client.content = '<p>Testing sender_creates_note 2026-12-17 @bob@mastodon.test</p>'
    assert mastodon.node.actor_has_received_object(BOB, NOTE) == 'Testing sender_creates_note 2026-12-17'
    assert mastodon.client.calls == [('received', NOTE)]


def test_a_note_is_its_text(mastodon):
    mastodon.client.content = ('<p>Testing a reply <span class="h-card"><a href="https://mastodon.test/@bob" '
                               'class="u-url mention">@<span>bob</span></a></span></p>')
    assert mastodon.node.note_content(BOB, NOTE) == 'Testing a reply'
    assert mastodon.client.calls == [('note', NOTE)]


def test_no_note_is_none(mastodon):
    assert mastodon.node.actor_has_received_object(BOB, NOTE) is None
    assert mastodon.node.note_content(BOB, NOTE) is None
