"""Which app a service call uses.

An app is the service's developer app: a Meta app (`facebook`, which also serves Instagram through Facebook), an
Instagram Login app (`instagram`), a Google client (`youtube`) or a Bluesky key (`bluesky`). A domain may have its own,
sealed in `connection_app`; otherwise the instance's from the environment is used. Each call runs in one domain's
context (`for_domain`): the member's home domain, at Connect and afterwards, and the services read their app through
`current(kind)`.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from flask import current_app

from app.extensions import db
from app.connections import KEY, SERVICES, Service, sealing_available, setting_name
from app.tables.connections import ConnectionApp
from app.sealing import SealUnavailable, seal_with, unseal_with
from app.utils import get_setting, set_setting

KINDS = ('facebook', 'instagram', 'youtube', 'bluesky')
# (client id's environment name, {secret field: environment name}); a Bluesky key has no client id
INSTANCE = {
    'facebook': ('FACEBOOK_APP_ID', {'client_secret': 'FACEBOOK_APP_SECRET'}),
    'instagram': ('INSTAGRAM_APP_ID', {'client_secret': 'INSTAGRAM_APP_SECRET'}),
    'youtube': ('YOUTUBE_OAUTH_CLIENT_ID', {'client_secret': 'YOUTUBE_OAUTH_SECRET'}),
    'bluesky': (None, {'key': 'BLUESKY_OAUTH_KEY'}),
}
SWITCHES = ('on', 'off')

_domain: ContextVar = ContextVar('connections_domain', default=None)


@dataclass(frozen=True)
class App:
    """One developer app, with its secret unsealed. `domain_id` is None for the instance's own."""
    kind: str
    client_id: str
    secret: dict = field(default_factory=dict)
    domain_id: int | None = None

    def get(self, name: str, default=None):
        """One field of the secret, `client_secret` say."""
        return self.secret.get(name, default)


def instance_app(kind: str) -> App | None:
    """The instance's app of this kind from the environment, or None when it is not fully set or the kind is not one of
    KINDS."""
    if kind not in INSTANCE:
        return None
    client_name, secrets = INSTANCE[kind]
    values = {name: current_app.config.get(env) or '' for name, env in secrets.items()}
    client_id = current_app.config.get(client_name) or '' if client_name else 'instance'
    if not client_id or not all(values.values()):
        return None
    return App(kind, client_id, values, None)


def domain_app(kind: str, domain_id: int | None) -> App | None:
    """The domain's own app, or None when it has none or its secret cannot be unsealed."""
    if domain_id is None:
        return None
    row = ConnectionApp.query.filter_by(site_domain_id=domain_id, kind=kind).first()
    if row is None:
        return None
    try:
        secret = unseal_with(KEY, row.sealed_secret)
    except SealUnavailable:
        return None
    return App(kind, row.client_id, secret, domain_id)


def app_for(kind: str, domain_id: int | None) -> App | None:
    """The domain's own app, else the instance's."""
    return domain_app(kind, domain_id) or instance_app(kind)


@contextmanager
def for_domain(domain_id: int | None):
    """Run service calls as `domain_id`'s: its app, its addresses."""
    token = _domain.set(domain_id)
    try:
        yield
    finally:
        _domain.reset(token)


def context_domain() -> int | None:
    """The domain whose app calls run under now (for_domain); None for the instance's."""
    return _domain.get()


def current(kind: str) -> App | None:
    """The app a call of this kind uses now. None when neither the domain nor the instance has one."""
    return app_for(kind, _domain.get())


def save_domain_app(domain_id: int, kind: str, client_id: str, secret: dict) -> bool:
    """Store a domain's own app. Whether it is a different app from the one its connections were made with (a new client
    id). The caller commits."""
    row = ConnectionApp.query.filter_by(site_domain_id=domain_id, kind=kind).first()
    changed = row is not None and row.client_id != client_id
    if row is None:
        row = ConnectionApp(site_domain_id=domain_id, kind=kind)
        db.session.add(row)
    row.client_id = client_id
    row.sealed_secret = seal_with(KEY, secret)
    return changed


def remove_domain_app(domain_id: int, kind: str) -> bool:
    """Forget a domain's own app. Whether there was one. The caller commits."""
    row = ConnectionApp.query.filter_by(site_domain_id=domain_id, kind=kind).first()
    if row is not None:
        db.session.delete(row)
        db.session.flush()
    return row is not None


def switch_name(service: str, domain_id: int) -> str:
    """The site setting that holds a domain's own switch for a service."""
    return f'connections_switch_{service}_{domain_id}'


def domain_switch(service: str, domain_id: int | None) -> str | None:
    """A domain's own 'on' or 'off' for a service, or None to follow the instance."""
    if domain_id is None:
        return None
    value = get_setting(switch_name(service, domain_id), None)
    return value if value in SWITCHES else None


def set_domain_switch(service: str, domain_id: int, value: str | None) -> None:
    """Store a domain's own switch. Anything but 'on' or 'off' clears it, so the domain follows the instance."""
    set_setting(switch_name(service, domain_id), value if value in SWITCHES else None)


def enabled(service: Service | None, domain_id: int | None = None) -> bool:
    """Members of `domain_id` may connect it and their posts go to it: the token key is set, an app is there for the
    domain (its own or the instance's), and the domain's switch is on, or follows the instance's, which is on. A service
    switched off keeps its connections but sends nothing."""
    if service is None or not sealing_available():
        return False
    switch = domain_switch(service.name, domain_id)
    if switch == 'off':
        return False
    with for_domain(domain_id):
        if not service.configured():
            return False
    return switch == 'on' or bool(get_setting(setting_name(service.name), False))


def enabled_services(domain_id: int | None = None) -> list[Service]:
    """The services a member of this domain may connect, in the order they were registered."""
    return [service for service in SERVICES.values() if enabled(service, domain_id)]


def connections_offered(user) -> bool:
    """The settings menu shows Connected accounts: a service is on for the member's domain, or they have a
    connection to show."""
    if not user.is_authenticated:
        return False
    return bool(enabled_services(user.site_domain_id) or user.social_connections)
