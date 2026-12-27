"""Shared fixture: a local author, a local viewer and a community, for tests of the Mastodon-compatible status
endpoints.
"""
import pytest

from tests.factories import make_community, make_user


@pytest.fixture
def mastodon_statuses_world(app, api_baseline):
    author = make_user(None, 'statusauthor', local=True)
    viewer = make_user(None, 'statusviewer', local=True)
    community = make_community('statuses')
    return {'author': author, 'viewer': viewer, 'community': community}
