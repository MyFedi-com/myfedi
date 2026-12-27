"""Shared reads: what a client API may show a viewer, as model rows and queries.

Every client API reads through here, so that a block, a ban, a private community or a local-only post is honoured the
same way by all of them. Nothing here builds an API's response shape.
"""
