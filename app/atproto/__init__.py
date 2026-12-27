"""ATProto: the protocol layer Bluesky's two account kinds share
(docs/superpowers/specs/2026-11-23-atproto-federation-design.md).

A member reaches the network through a Session: their own account, connected by OAuth (app.connections.bluesky), or one
PieFed hosts for them on its own PDS. Everything built on a session works the same for both.
"""


class Session:
    """One account's way to call its PDS. `did` is the account, `pds` its server's base address, and `xrpc` sends
    one call there with the account's own authorization, answering the checked response (app.connections.http.check)
    or raising its ServiceError."""
    did: str = ''
    pds: str = ''

    def xrpc(self, method: str, nsid: str, **kwargs):
        """Send one call to the account's PDS and answer its checked response; each kind of account authorizes it its
        own way."""
        raise NotImplementedError
