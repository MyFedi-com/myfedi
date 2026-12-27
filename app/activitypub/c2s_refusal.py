"""The refusal the writing half of the C2S API raises. The outbox (app.activitypub.c2s) catches this one class for the
modules it calls (feeds, media, mutes, polls), each of which may have a default status of its own."""


class Refused(Exception):
    """A request the server will not carry out, answered with `status` (else the class's `default_status`) and the
    reason."""
    default_status = 422

    def __init__(self, message: str, status: int | None = None):
        """`status` overrides the class's `default_status` for one refusal."""
        super().__init__(message)
        self.status = self.default_status if status is None else status
