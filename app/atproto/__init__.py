"""ATProto: the protocol layer Bluesky's two account kinds share (spec 2026-11-23-atproto-federation-design.md §4).

A member reaches the network through a Session: their own account, connected by OAuth (app.connections.bluesky), or
one PieFed hosts for them on its own PDS. Everything built on a session works the same for both.
"""


class Session:
    """One account's way to call its PDS. `did` is the account, `pds` its server's base address, and `xrpc` sends
    one call there with the account's own authorization, answering the checked response (app.connections.http.check)
    or raising its ServiceError."""
    did: str = ''
    pds: str = ''

    def xrpc(self, method: str, nsid: str, **kwargs):
        raise NotImplementedError
