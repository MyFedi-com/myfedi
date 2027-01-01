"""The question a web server asks before it fetches a certificate for a name: is it one of ours?

`GET /tls-check?domain=<name>` answers 200 for a hosted domain and for `www.` before one, and 404 for anything else:
Caddy's `on_demand_tls` `ask`, and the contract of a Bluesky PDS's route of the same name. `GET /tls-check/names` lists
the same names, for a copy kept beside the web server and used while the app is down. `docs/hosted-domain-certificates.md`
has the web server's side.

Both are for the web server alone. They are asked by an internal name, so `resolve_storefront` lets them through on any
host (ANY_HOST_ENDPOINTS), and a request that came through a proxy is answered 404. They depend on no session, account,
bot challenge or private instance (app.login_gate.OPEN, and the early return in app.request_hooks), and never redirect,
since the web server follows none.
"""
import re

from flask import Blueprint, Response, request

from app.storefront import domain_rows, is_local_server_name, normalise_host

bp = Blueprint('tls_check', __name__)
_HOST_NAME = re.compile(r'[a-z0-9.-]+')


def certificate_names() -> tuple[str, ...]:
    """Every name that may have a certificate, each domain's before its `www.`. An onion has none to have, and no
    authority gives one to localhost or an IP address. No query while `domain_rows` is cached."""
    hosts = [normalise_host(row.domain) for row in domain_rows() if not row.is_onion]
    return tuple(dict.fromkeys(name for host in hosts if not is_local_server_name(host)
                               for name in (host, f'www.{host}')))


def _answer(body: str, status: int = 200) -> Response:
    """A plain text answer that nothing may keep: a domain can be added or removed at any time."""
    return Response(body, status=status, mimetype='text/plain', headers={'Cache-Control': 'no-store'})


def _proxied() -> bool:
    """Whether the request came through a proxy. The header's presence decides, never what it says: a client can add
    one, which only refuses it, and cannot take away the one a proxy adds."""
    return 'X-Forwarded-For' in request.headers


@bp.route('/tls-check', methods=['GET'])
def tls_check():
    """Whether `domain` may have a certificate. The answer is a status; the body is for a person reading a log."""
    if _proxied():
        return _answer('Not found\n', 404)
    domain = request.args.get('domain', '').lower()
    if not domain:
        return _answer('The domain parameter is missing\n', 400)
    # The pattern first: normalise_host would drop a port, and a name with one is not a host name
    if not _HOST_NAME.fullmatch(domain) or normalise_host(domain) not in certificate_names():
        return _answer('Not hosted here\n', 404)
    return _answer('Hosted here\n')


@bp.route('/tls-check/names', methods=['GET'])
def names():
    """Every name `tls_check` answers 200 for, one a line."""
    if _proxied():
        return _answer('Not found\n', 404)
    return _answer(''.join(f'{name}\n' for name in certificate_names()))
