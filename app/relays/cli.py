"""The `flask relays` commands, registered from app/cli.py: add, remove, retry and list relays, as the admin page does,
and follow the accepted ones again (`refresh`)."""
import sys

import click

from app.extensions import db
from app.models import Relay
from app.relays import RELAY_ACCEPTED
from app.relays import subscribe as relay_subscribe


def register_relay_commands(app) -> None:
    """Adds the `relays` command group to the app's CLI."""
    @app.cli.group('relays')
    def relays():
        """Subscribe this instance to ActivityPub relays."""

    @relays.command('add')
    @click.argument('url')
    def add(url):
        try:
            relay = relay_subscribe.add_relay(url)
        except relay_subscribe.RelayError as error:
            click.echo(str(error))
            sys.exit(1)
        click.echo(f'{relay.url}: {relay.style}, {relay.state}')

    def _row(url):
        relay = db.session.query(Relay).filter_by(url=url.strip()).first()
        if relay is None:
            click.echo('no such relay')
            sys.exit(1)
        return relay

    @relays.command('remove')
    @click.argument('url')
    def remove(url):
        relay_subscribe.remove_relay(_row(url))
        click.echo('removed')

    @relays.command('retry')
    @click.argument('url')
    def retry(url):
        relay = _row(url)
        try:
            relay_subscribe.retry_relay(relay)
        except relay_subscribe.RelayError as error:
            click.echo(str(error))
            sys.exit(1)
        click.echo(f'{relay.url}: {relay.state}')

    @relays.command('refresh')
    def refresh():
        """Follow every accepted relay again, so a relay that gave up during a restart delivers again."""
        accepted = db.session.query(Relay).filter_by(state=RELAY_ACCEPTED).count()
        failed = relay_subscribe.refresh_relays()
        for relay, error in failed:
            click.echo(f'{relay.url}: {error}')
        click.echo(f'refreshed {accepted - len(failed)} accepted relay(s)')
        if failed:
            sys.exit(1)

    @relays.command('list')
    def list_relays():
        for relay in db.session.query(Relay).order_by(Relay.created_at):
            click.echo(f'{relay.url}\t{relay.style}\t{relay.state}\t{relay.last_error or ""}')
