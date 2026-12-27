"""A link preview for fediverse servers on a members-only domain (app/fediverse_preview.py).

A fediverse server that fetches a community or profile page signed out, with a browser's Accept header, gets a page with
the actor's handle and the site's name instead of the login redirect. The page must show nothing that an unsigned
ActivityPub fetch of the same actor does not, so an actor the ActivityPub branch refuses gets no preview. The page
renderers are doubled: their login redirect is tested with them.
"""
import re
from types import SimpleNamespace

import pytest
from flask import g

from app import db, fediverse_preview
from app.activitypub import routes as activitypub_routes
from tests.factories import make_community, make_user
from tests.test_actor_profiles import _double_the_renderers, seed_actors

LEMMY = 'Lemmy/0.19.13; +https://lemmy.example'
FIREFOX = 'Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0'


def fetch(app, path, agent=LEMMY, accept='text/html', method='get'):
    """Request `path` with the given User-Agent and Accept headers."""
    with app.test_client() as client:
        return getattr(client, method)(path, headers={'Accept': accept, 'User-Agent': agent})


def members_only(monkeypatch, private=True):
    """A site that asks for a login (unless `private` is False). Returns the doubled renderers' calls and the local
    instance.
    """
    site, instance = seed_actors()
    site.private_instance = private
    site.name = 'Quiet Place'
    db.session.commit()
    return _double_the_renderers(monkeypatch), instance


def test_a_fediverse_server_gets_a_community_preview_with_its_handle_only(app, db_session, monkeypatch):
    calls, _ = members_only(monkeypatch)
    community = make_community(name='books')
    community.description = 'members only: what we read'
    db.session.commit()
    handle = community.lemmy_link()

    response = fetch(app, '/c/books')

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert calls['show_community'] == []
    assert handle.startswith('!books@')
    assert f'<meta property="og:title" content="{handle}">' in page
    assert '<meta property="og:description" content="A community on Quiet Place">' in page
    assert '<meta property="og:site_name" content="Quiet Place">' in page
    assert re.search(r'<meta property="og:url" content="https?://[^"]+/c/books">', page)
    assert '<meta name="robots" content="noindex">' in page
    assert 'members only' not in page   # the summary is what secure mode withholds
    assert '<script' not in page and 'stylesheet' not in page
    assert 'href="/auth/login?next=/c/books"' in page


def test_the_preview_is_never_cached_and_varies_by_user_agent(app, db_session, monkeypatch):
    """The same URL sends a browser to the login page, so no cache may give one the other's answer."""
    members_only(monkeypatch)
    make_community(name='books')

    response = fetch(app, '/c/books')

    assert response.headers['Cache-Control'] == 'no-store'
    assert {'Accept', 'User-Agent'} <= {field.strip() for field in response.headers['Vary'].split(',')}


def test_a_fediverse_server_gets_a_profile_preview_with_its_handle_only(app, db_session, monkeypatch):
    calls, instance = members_only(monkeypatch)
    alice = make_user(instance, 'alice', local=True)
    alice.about = 'secret bio'
    db.session.commit()
    handle = '@' + alice.lemmy_link()

    response = fetch(app, '/u/alice', agent='Mastodon/4.4.0 (http.rb/5.2.0; +https://mastodon.example/)')

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert calls['show_profile'] == []
    assert handle.startswith('@alice@')
    assert f'<meta property="og:title" content="{handle}">' in page
    assert '<meta property="og:description" content="An account on Quiet Place">' in page
    assert 'secret bio' not in page


@pytest.mark.parametrize('agent', [FIREFOX, '', 'curl/8.11.0'])
def test_anything_but_fediverse_software_gets_the_page_as_before(app, db_session, monkeypatch, agent):
    calls, _ = members_only(monkeypatch)
    community = make_community(name='books')

    response = fetch(app, '/c/books', agent=agent)

    assert response.get_data(as_text=True) == 'HTML:show_community'
    assert calls['show_community'] == [community]


def test_an_open_domain_serves_its_own_page(app, db_session, monkeypatch):
    """There is no login to get past, and the page has Open Graph tags of its own."""
    calls, _ = members_only(monkeypatch, private=False)
    community = make_community(name='books')

    assert fetch(app, '/c/books').get_data(as_text=True) == 'HTML:show_community'
    assert calls['show_community'] == [community]


def test_an_activitypub_request_still_gets_the_actor_document(app, db_session, monkeypatch):
    members_only(monkeypatch)
    make_community(name='books')

    response = fetch(app, '/c/books', accept='application/activity+json')

    assert response.status_code == 200
    assert response.json['type'] == 'Group'


def test_a_head_request_is_answered_as_before(app, db_session, monkeypatch):
    calls, _ = members_only(monkeypatch)
    community = make_community(name='books')

    fetch(app, '/c/books', method='head')

    assert calls['show_community'] == [community]


def test_a_domain_that_does_not_federate_shows_no_preview(app, db_session, monkeypatch):
    """An unsigned ActivityPub fetch is a 404 there: the actor does not exist to other servers."""
    calls, _ = members_only(monkeypatch)
    community = make_community(name='books')
    monkeypatch.setattr(fediverse_preview, 'current_storefront', lambda: SimpleNamespace(federates=False))

    assert fetch(app, '/c/books').get_data(as_text=True) == 'HTML:show_community'
    assert calls['show_community'] == [community]


@pytest.mark.parametrize('refusal', ['local_only', 'private', 'remote', 'community_local_only', 'owned_elsewhere'])
def test_a_community_the_activitypub_branch_refuses_gets_no_preview(app, db_session, monkeypatch, refusal):
    calls, _ = members_only(monkeypatch)
    community = make_community(name='books')
    path = '/c/books'
    if refusal in ('local_only', 'private'):
        setattr(community, refusal, True)
    elif refusal == 'remote':
        community.ap_id = 'books@peer.example'
        path = '/c/books@peer.example'
    else:
        monkeypatch.setattr(activitypub_routes, refusal, lambda obj: True)
    db.session.commit()

    assert fetch(app, path).get_data(as_text=True) == 'HTML:show_community'
    assert calls['show_community'] == [community]


@pytest.mark.parametrize('refusal', ['remote', 'deleted', 'banned', 'user_local_only', 'owned_elsewhere'])
def test_a_user_the_activitypub_branch_refuses_gets_no_preview(app, db_session, monkeypatch, refusal):
    """The route's own lookups never return a deleted or banned local account. resolve_remote_handle is doubled to hand
    one over, so that the preview's own guard is tested.
    """
    calls, instance = members_only(monkeypatch)
    user = make_user(instance, 'bob', local=refusal != 'remote')
    path = '/u/bob'
    if refusal == 'remote':
        path = '/u/bob@peer.example'
    elif refusal in ('deleted', 'banned'):
        setattr(user, refusal, True)
        path = '/u/bob@unknown.example'
        monkeypatch.setattr(activitypub_routes, 'resolve_remote_handle', lambda actor: user)
    else:
        monkeypatch.setattr(activitypub_routes, refusal, lambda obj: True)
    db.session.commit()

    assert fetch(app, path).get_data(as_text=True) == 'HTML:show_profile'
    assert calls['show_profile'] == [user]


def test_a_signed_in_reader_is_not_shown_a_preview(app, db_session, monkeypatch):
    seed_actors()
    with app.test_request_context('/c/books', headers={'User-Agent': LEMMY, 'Accept': 'text/html'}):
        g.site = SimpleNamespace(private_instance=True)
        assert fediverse_preview.wants_preview() is True
        monkeypatch.setattr(fediverse_preview, 'current_user', SimpleNamespace(is_authenticated=True))
        assert fediverse_preview.wants_preview() is False
