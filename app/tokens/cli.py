"""`flask tokens`: the modern UI's token sets from the command line: a domain's set is installed from
a file, and the default set's stylesheet is regenerated from its JSON.

- `flask tokens build-default`: writes app/static/css/modern/tokens.default.css from app/tokens/default.tokens.json.
- `flask tokens set-domain <domain>`: the token set on standard input becomes that domain's, once it validates.
- `flask tokens clear-domain <domain>`: removes the domain's set, so its default theme's counterpart, or else the
  defaults, show.
"""
import sys

import click

from app.extensions import db
from app.tables.themes import TokenSet
from app.storefront import domain_for_host
from app.tokens import DEFAULT_CSS_PATH, default_css, load, store


def domain_instance_id(name: str) -> int | None:
    """The instance id that owns a hosted domain's set, or None for a domain not hosted here."""
    found = domain_for_host(name)
    return found.instance_id if found is not None else None


def register_token_commands(app) -> None:
    """Add the `flask tokens` group to the app's CLI."""
    @app.cli.group('tokens')
    def tokens():
        """The modern UI's design token sets."""

    @tokens.command('build-default')
    def build_default():
        """Write the default set's stylesheet (tokens.default.css) from default.tokens.json."""
        with open(DEFAULT_CSS_PATH, 'w', encoding='utf-8') as handle:
            handle.write(default_css())
        click.echo(DEFAULT_CSS_PATH)

    @tokens.command('set-domain')
    @click.argument('domain')
    def set_domain(domain):
        """Make the token set on standard input DOMAIN's. Nothing is stored unless it validates whole."""
        instance_id = domain_instance_id(domain)
        if instance_id is None:
            click.echo(f'No domain {domain}')
            sys.exit(1)
        data, failures = load(sys.stdin.buffer.read())
        failures = failures or store('domain', instance_id, data)
        if failures:
            click.echo('\n'.join(failures))
            sys.exit(1)
        db.session.commit()
        click.echo(f'{domain}: token set stored')

    @tokens.command('clear-domain')
    @click.argument('domain')
    def clear_domain(domain):
        """Remove DOMAIN's token set: its pages go back to the defaults."""
        instance_id = domain_instance_id(domain)
        if instance_id is None:
            click.echo(f'No domain {domain}')
            sys.exit(1)
        db.session.query(TokenSet).filter_by(owner_kind='domain', owner_id=instance_id).delete()
        db.session.commit()
        click.echo(f'{domain}: token set removed')
