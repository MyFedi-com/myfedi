"""/u/<actor> for a remote handle this instance has never seen: it is looked up, so a member can reach the profile and
its Follow button. Only signed-in members' HTML requests do this, and a blocked instance is a 404.
"""

import pytest

from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def resolve_spy(monkeypatch):
    """Replace the webfinger lookup, recording every address it is asked for."""
    calls = []

    def fake_search(address, allow_fetch=True):
        calls.append(address)
        return fake_search.result

    fake_search.result = None
    monkeypatch.setattr('app.activitypub.routes.search_for_user', fake_search, raising=False)
    return fake_search, calls


def test_anonymous_request_does_not_resolve(app, db_session, resolve_spy):
    _, calls = resolve_spy

    with app.test_client() as client:
        response = client.get('/u/wakko@mastodon.example')

    assert response.status_code == 404
    assert calls == [], 'no outbound lookup may happen for an anonymous request'


def test_activitypub_request_does_not_resolve(app, db_session, resolve_spy):
    """A remote server asking for /u/foo@bar.example wants to know whether we host that user. Resolving it would answer
    the wrong question and let that server make us fetch a third host.
    """
    _, calls = resolve_spy

    with app.test_client() as client:
        response = client.get('/u/wakko@mastodon.example',
                              headers={'Accept': 'application/activity+json'})

    assert response.status_code == 400
    assert calls == [], 'no outbound lookup may happen for an ActivityPub request'


def test_unresolvable_handle_still_returns_404(app, db_session, resolve_spy):
    fake_search, calls = resolve_spy
    fake_search.result = None
    make_instance('test.piefed.local', software='piefed')  # local instance must be id 1
    local = make_user(None, 'localuser', local=True)

    with app.test_client() as client:
        with client.session_transaction() as session:
            session['_user_id'] = str(local.id)
            session['_fresh'] = True
        response = client.get('/u/wakko@mastodon.example')

    assert response.status_code == 404
    assert calls == ['wakko@mastodon.example'], 'the lookup should have been attempted once'


def test_banned_instance_returns_404_not_500(app, db_session, resolve_spy):
    """search_for_user raises for a banned instance instead of returning None. `attempted` proves the 404 comes from
    handling that, not from never looking the handle up.
    """
    make_instance('test.piefed.local', software='piefed')  # local instance must be id 1
    local = make_user(None, 'localuser', local=True)
    attempted = []

    def raising_search(address, allow_fetch=True):
        attempted.append(address)
        raise Exception('mastodon.example is blocked.')

    import app.activitypub.routes as ap_routes
    ap_routes.search_for_user = raising_search

    with app.test_client() as client:
        with client.session_transaction() as session:
            session['_user_id'] = str(local.id)
            session['_fresh'] = True
        response = client.get('/u/wakko@mastodon.example')

    assert attempted == ['wakko@mastodon.example']
    assert response.status_code == 404

