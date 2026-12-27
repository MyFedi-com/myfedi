"""Shared fixture: the site row in `g.site` with NSFW and NSFL turned on, for tests that create feeds through the API."""
import pytest
from flask import g

from app import db
from app.models import Site


@pytest.fixture
def api_site(app, site):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.enable_nsfw = g.site.enable_nsfl = True
    db.session.commit()
