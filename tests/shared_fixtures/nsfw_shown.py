"""A site that shows NSFW and NSFL content, for tests of what a reader's own settings, or the site's content warning, do with
it. A new site's switches are off, which keeps all of it off every page (app.local_only.switched_off)."""
import pytest

from app import db
from app.models import default_config
from app.storefront import clear_domain_cache


@pytest.fixture
def nsfw_shown(db_session):
    """Both switches of the default domain on; every domain that sets none of its own has them on too."""
    config = default_config()
    config.enable_nsfw = config.enable_nsfl = True
    db.session.commit()
    clear_domain_cache()
