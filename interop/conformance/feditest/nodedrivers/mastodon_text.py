"""FediTest's stock Mastodon driver (MastodonSaasNodeDriver at the pinned feditest 41cfd61), with two of its answers
fixed.

- A note's text: the stock driver answers a status's `content` HTML where the system2 tests compare the plain text
  posted (reply_single_hop.py:76 and :79, direct_addressing.py:56). This one answers the text, read the way the PieFed
  driver reads PieFed's (piefed_mapping.mastodon_text), without a sender driver's trailing Mention of the reader, as
  the PieFed driver drops one (without_mention).
- A follow asked about from the leader's side: follow_receive.py:81 asks the Mastodon node whether the PieFed account
  follows the Mastodon one (actor_is_following_actor with a follower on another node), and the stock driver raises
  "failed to find account" for any account it does not hold. A follower on another node is answered here from the
  leader's own followers, the same fact as actor_is_followed_by_actor. A follower on this node is asked as before.

Everything else is the stock driver's.
"""
from feditest import nodedriver
from feditest.nodedrivers import AccountManager, NodeConfiguration
from feditest.nodedrivers.mastodon import MastodonNode, MastodonSaasNodeDriver

from interop.conformance.piefed_mapping import mastodon_text


class MastodonTextNode(MastodonNode):

    """The stock Mastodon node, answering notes as text and follows of accounts it does not hold; see the module
    docstring."""
    def _holds(self, actor_acct_uri: str) -> bool:
        """Whether `actor_acct_uri` is an account on this node (its host, not just its userid: the stock lookup matches
        the userid alone, so another node's `bob` would be read as ours)."""
        return actor_acct_uri.rpartition('@')[2] == self.hostname

    def _reader_urls(self, actor_acct_uri: str) -> tuple[str, ...]:
        """Every form the reader's trailing Mention takes: a link to its actor or profile page (Mastodon's own markup),
        or its handle as plain text (a sender that does not link it)."""
        account = self._get_mastodon_client_by_actor_acct_uri(actor_acct_uri).account_dict()
        return account.get('uri') or '', account.get('url') or '', '@' + actor_acct_uri.removeprefix('acct:')

    def actor_is_following_actor(self, actor_acct_uri: str, leader_actor_acct_uri: str) -> bool:
        """As the stock driver, except for a follower on another node, which is answered from the leader's own
        followers."""
        if not self._holds(actor_acct_uri) and self._holds(leader_actor_acct_uri):
            return super().actor_is_followed_by_actor(leader_actor_acct_uri, actor_acct_uri)
        return super().actor_is_following_actor(actor_acct_uri, leader_actor_acct_uri)

    def actor_has_received_object(self, actor_acct_uri: str, object_uri: str) -> str | None:
        """The received note's plain text, without the Mention that addressed the reader; None when it has not arrived.
        """
        content = super().actor_has_received_object(actor_acct_uri, object_uri)
        return None if content is None else mastodon_text(content, self._reader_urls(actor_acct_uri))

    def note_content(self, actor_acct_uri: str, note_uri: str) -> str | None:
        """The note's plain text as this actor reads it, where the stock driver answers its HTML."""
        content = super().note_content(actor_acct_uri, note_uri)
        return None if content is None else mastodon_text(content, self._reader_urls(actor_acct_uri))


@nodedriver
class MastodonTextNodeDriver(MastodonSaasNodeDriver):
    """A Mastodon that already runs as SaaS (the interop stack's), answering notes as text; see the module docstring."""

    def _provision_node(self, rolename: str, config: NodeConfiguration, account_manager: AccountManager | None) -> MastodonTextNode:
        return MastodonTextNode(rolename, config, account_manager)
