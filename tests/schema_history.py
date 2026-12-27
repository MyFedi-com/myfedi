"""Helpers for the tests of older migrations: loading one, and either putting back the schema it was written for or
fitting its SQL to today's."""
import importlib.util
from pathlib import Path


def load_revision(pattern: str):
    """The migration module whose file matches `pattern` under migrations/versions."""
    path = next(Path(__file__).parent.parent.glob(f'migrations/versions/{pattern}'))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DomainConfigMigrations:
    """Undoes and redoes, as one step, the migrations that moved settings into domain_config, so that an older
    migration's test finds the tables it was written for. Call `downgrade` first and `upgrade` last, both inside an
    alembic Operations context.

    Every later migration that adds a domain_config column must be in `self.later`, in revision order, or the redo
    leaves the table without it for the rest of the suite. `PrimaryAndDefault` is undone first and redone last, as these
    migrations name site_domain's is_default and the index they make."""

    def __init__(self):
        self.table = load_revision('b9e4d2a7c1f6_domain_config.py')
        self.settings = load_revision('c3f7a1e9d5b8_domain_config_settings.py')
        self.registration = load_revision('f5b1d8e3a7c9_domain_config_one_registration.py')
        self.later = [load_revision('d5e8b3f1a7c4_domain_config_captcha_kind.py'),
                      load_revision('a3f7c1e9d2b4_domain_config_default_ui.py'),
                      load_revision('d6a0f4b2c8e3_domain_config_show_scores.py'),
                      load_revision('c7e2a9f4b1d3_domain_config_join_url.py'),
                      load_revision('e8b4d2f6a1c9_domain_config_local_feed_all_domains.py'),
                      load_revision('f2c6a8e1b4d7_domain_config_taglines.py')]
        self.primary = PrimaryAndDefault()

    def downgrade(self):
        self.primary.downgrade()
        for migration in reversed(self.later):
            migration.downgrade()
        self.registration.downgrade()
        self.settings.downgrade()
        self.table.downgrade()

    def upgrade(self):
        self.table.upgrade()
        self.settings.upgrade()
        self.registration.upgrade()
        for migration in self.later:
            migration.upgrade()
        self.primary.upgrade()


class PrimaryAndDefault:
    """Undoes and redoes the migrations that renamed site_domain.is_default to is_primary, added site.default_domain_id
    and renamed ix_domain_config_first. For a test that runs an older migration naming any of those, or that needs a
    site_domain table no other table refers to. Call both methods inside an alembic Operations context; between the two,
    the test's own SQL names the column is_default too."""

    def __init__(self):
        self.migrations = [load_revision('e4b8c2d6a1f3_site_domain_is_primary.py'),
                           load_revision('b2d6f8a4c1e7_site_default_domain.py')]

    def downgrade(self):
        for migration in reversed(self.migrations):
            migration.downgrade()

    def upgrade(self):
        for migration in self.migrations:
            migration.upgrade()


def on_todays_schema(module):
    """`module`, an older migration loaded for a test that runs its SQL on today's schema: each of its SQL strings that
    names site_domain.is_default names is_primary instead."""
    for name, value in list(vars(module).items()):
        if isinstance(value, str) and 'is_default' in value:
            setattr(module, name, value.replace('is_default', 'is_primary'))
    return module
