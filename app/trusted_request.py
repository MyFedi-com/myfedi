"""Which callers the rate limits leave alone."""
from config import ip_list
from flask import current_app, request

from app.onion import is_onion_request


def is_trusted_request():
    """Whether this caller is exempt from the APIs' rate limits.

    `debug` exempts everything, which is what a development instance wants and
    is why the two limits it lifts -- /user/login and /user/verify_credentials --
    are never metered in tests.

    D1396: `ip_list` rather than a bare `in`. The configured value is a list when
    nothing set it and a STRING when the environment did, and over a string `in`
    is a substring test -- `'2.168.1.1' in '192.168.1.10'` is true. Normalised at
    both ends by the one function so a config set any other way cannot bring the
    substring test back.
    """
    if current_app.debug:
        return True
    # remote_addr of an onion request is the tor container, shared by every onion visitor: never an exemption.
    if is_onion_request():
        return False
    if request.remote_addr in ip_list(current_app.config['SKIP_RATE_LIMIT_IPS']):
        return True
    return False
