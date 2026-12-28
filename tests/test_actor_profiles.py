"""The three actor-profile endpoints in app/activitypub/routes.py: user_profile (/u/<actor>), community_profile
(/c/<actor>) and feed_profile (/f/<actor>). Each serves an actor as ActivityPub JSON or as HTML, chosen by the Accept
header. The HTML renderers and the remote-handle resolver are doubled in most tests, so a browser request asserts who
was handed to the renderer. A lookup that returns None for a remote handle: tests/test_remote_handle_resolution.py.
"""

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from tests.factories import (make_community, make_local_feed, make_site, make_user,
                             seed_community_owner)

AP_ACCEPT = 'application/activity+json'
LD_ACCEPT = 'application/ld+json'


def profile_get(app, path, accept=None):
    """GET an actor-profile endpoint through the real route, with a real Accept header, because parsing it is part of
    what is tested."""
    headers = {'Accept': accept} if accept is not None else {}
    with app.test_client() as client:
        return client.get(path, headers=headers)


def seed_actors(host='peer.example'):
    """A Site row plus the Instance and local User with id 1, which make_community's foreign keys need."""
    site = make_site()
    instance = seed_community_owner(host)
    db.session.commit()
    return site, instance


def _double_the_renderers(monkeypatch):
    """Stop the three HTML renderers and the remote-handle resolver from running, and return what each renderer was
    given. Without this a lookup that finds nobody could make a real request."""
    calls = {}
    for name in ('show_profile', 'show_community', 'show_feed'):
        calls[name] = []
        # The routes reach all three through their modules, so they are doubled there.
        owner = {'show_community': activitypub_routes.community_routes,
                 'show_profile': activitypub_routes.user_routes,
                 'show_feed': activitypub_routes.feed_routes}[name]
        monkeypatch.setattr(owner, name,
                            lambda obj, _n=name, **_options: calls[_n].append(obj) or f'HTML:{_n}')
    monkeypatch.setattr(activitypub_routes, 'resolve_remote_handle', lambda actor: None)
    return calls


def test_an_activity_json_accept_header_selects_the_activitypub_document(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.json['type'] == 'Group'


def test_an_ld_json_accept_header_also_selects_the_activitypub_document(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=LD_ACCEPT)

    assert response.status_code == 200
    assert response.content_type == 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def test_a_browser_accept_header_selects_the_html_renderer(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community_id = community.id
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept='text/html')

    assert response.status_code == 200
    assert len(calls['show_community']) == 1
    assert calls['show_community'][0].id == community_id


def test_no_accept_header_at_all_selects_the_html_renderer(app, db_session, monkeypatch):
    """A request with no Accept header is a browser's."""
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books')

    assert response.status_code == 200
    assert len(calls['show_community']) == 1


def test_a_local_community_is_resolved_by_its_profile_id(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['preferredUsername'] == 'books'


@pytest.mark.parametrize('path, canonical', [('/c/BOOKS', 'https://test.piefed.local/c/books'),
                                             ('/f/NEWS', 'https://test.piefed.local/f/news'),
                                             ('/u/ALICE', 'https://test.piefed.local/u/alice')])
def test_a_mixed_case_profile_request_gets_the_canonical_id_and_username(
        app, db_session, monkeypatch, path, canonical):
    """The lookups are case-insensitive, so the document's id and username come from the row, not from the path."""
    site, instance = seed_actors()
    make_community(name='books', host='test.piefed.local')
    make_local_feed('news', public=True)
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, path, accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['id'] == canonical
    assert response.json['preferredUsername'] == canonical.rsplit('/', 1)[1]


def test_a_local_community_with_a_non_null_ap_id_is_not_found(app, db_session, monkeypatch):
    """`ap_id` marks a remote row, and make_community leaves it None, so it is set here to show that the local lookup
    asks for None."""
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.ap_id = 'books@test.piefed.local'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_a_remote_community_refuses_an_activitypub_request(app, db_session, monkeypatch):
    seed_actors()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books@peer.example', accept=AP_ACCEPT)

    assert response.status_code == 400


def test_a_remote_community_serves_html_to_a_browser(app, db_session, monkeypatch):
    site, instance = seed_actors()
    community = make_community(name='books', host='peer.example')
    community.ap_id = 'books@peer.example'
    db.session.commit()
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books@peer.example', accept='text/html')

    assert response.status_code == 200
    assert len(calls['show_community']) == 1


def test_a_banned_remote_community_is_not_found(app, db_session, monkeypatch):
    site, instance = seed_actors()
    community = make_community(name='books', host='peer.example')
    community.ap_id = 'books@peer.example'
    community.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books@peer.example', accept='text/html')

    assert response.status_code == 404


def test_a_banned_local_community_is_not_found(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_an_unknown_community_returns_404_to_an_activitypub_request(app, db_session, monkeypatch):
    seed_actors()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/nosuch', accept=AP_ACCEPT)

    assert response.status_code == 404
    # a miss is never cached
    assert response.headers['Cache-Control'] == 'no-store'


def test_an_unknown_community_returns_404_to_an_anonymous_browser(app, db_session, monkeypatch):
    """Only a signed-in caller is redirected."""
    seed_actors()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/nosuch', accept='text/html')

    assert response.status_code == 404


def test_a_local_only_community_refuses_an_activitypub_request(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.local_only = True
    community.private = False
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 403


def test_a_private_community_refuses_an_activitypub_request(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.local_only = False
    community.private = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 403


def test_a_local_only_community_still_serves_html(app, db_session, monkeypatch):
    """The refusal is for ActivityPub requests only."""
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.local_only = True
    db.session.commit()
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept='text/html')

    assert response.status_code == 200
    assert len(calls['show_community']) == 1


def test_the_community_document_carries_its_federation_contract(app, db_session, monkeypatch):
    """The fields a remote instance needs to store the community, deliver to it and check its signatures."""
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.public_key = 'PUBKEY'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    data = response.json
    assert data['id'] == 'https://test.piefed.local/c/books'
    assert data['inbox'] == 'https://test.piefed.local/c/books/inbox'
    assert data['outbox'] == 'https://test.piefed.local/c/books/outbox'
    assert data['endpoints']['sharedInbox'] == 'https://test.piefed.local/inbox'
    assert data['publicKey']['id'] == 'https://test.piefed.local/c/books#main-key'
    assert data['publicKey']['publicKeyPem'] == 'PUBKEY'


def test_the_community_response_headers_are_set(app, db_session, monkeypatch):
    """The body depends on the Accept header, so a shared cache that did not vary on it could serve this JSON to a
    browser. Flask-Compress appends Accept-Encoding to the route's own Vary, and the whole string is asserted because a
    search for 'Accept' would match Accept-Encoding alone."""
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=300'
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'
    assert 'rel="alternate"' in response.headers['Link']


def test_a_community_description_adds_summary_and_source(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.description_html = '<p>About books</p>'
    community.description = 'About books'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['summary'] == '<p>About books</p>'
    assert response.json['source'] == {'content': 'About books', 'mediaType': 'text/markdown'}


def test_a_community_without_a_description_omits_both_keys(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'summary' not in response.json
    assert 'source' not in response.json


def test_a_community_theme_is_included(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.theme = 'dark'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['theme'] == 'dark'


def test_a_community_without_a_theme_omits_the_key(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    community.theme = None
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'theme' not in response.json


def test_an_absolute_community_icon_url_is_used_as_is(app, db_session, monkeypatch):
    """`icon_image()` is doubled, because this is about the URL and not image storage. The File row is real, because
    `icon_id` is a foreign key."""
    seed_actors()
    from app.models import File
    icon_file = File()
    db.session.add(icon_file)
    db.session.commit()
    community = make_community(name='books', host='test.piefed.local')
    community.icon_id = icon_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(community), 'icon_image',
                        lambda self, size='default': 'https://cdn.example/icon.png')

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon'] == {'type': 'Image', 'url': 'https://cdn.example/icon.png'}


def test_a_relative_community_icon_url_is_prefixed_with_the_server_url(app, db_session, monkeypatch):
    seed_actors()
    from app.models import File
    icon_file = File()
    db.session.add(icon_file)
    db.session.commit()
    community = make_community(name='books', host='test.piefed.local')
    community.icon_id = icon_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(community), 'icon_image',
                        lambda self, size='default': '/static/icon.png')

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon']['url'] == 'https://test.piefed.local/static/icon.png'


def test_a_community_with_no_icon_omits_the_key(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'icon' not in response.json


def test_an_absolute_community_header_url_is_used_as_is(app, db_session, monkeypatch):
    """The header image has its own code, so it is tested apart from the icon."""
    seed_actors()
    from app.models import File
    header_file = File()
    db.session.add(header_file)
    db.session.commit()
    community = make_community(name='books', host='test.piefed.local')
    community.image_id = header_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(community), 'header_image',
                        lambda self: 'https://cdn.example/header.png')

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image'] == {'type': 'Image', 'url': 'https://cdn.example/header.png'}


def test_a_relative_community_header_url_is_prefixed(app, db_session, monkeypatch):
    seed_actors()
    from app.models import File
    header_file = File()
    db.session.add(header_file)
    db.session.commit()
    community = make_community(name='books', host='test.piefed.local')
    community.image_id = header_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(community), 'header_image', lambda self: '/static/header.png')

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image']['url'] == 'https://test.piefed.local/static/header.png'


def test_a_community_with_no_header_image_omits_the_key(app, db_session, monkeypatch):
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'image' not in response.json


def test_community_languages_are_listed(app, db_session, monkeypatch):
    seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    from app.models import Language
    language = Language(code='en', name='English')
    db.session.add(language)
    db.session.commit()
    community.languages.append(language)
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert {'identifier': 'en', 'name': 'English'} in response.json['language']


def test_a_community_with_no_languages_gets_an_empty_language_list(app, db_session, monkeypatch):
    """The key is always present, unlike the optional fields."""
    seed_actors()
    make_community(name='books', host='test.piefed.local')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/c/books', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['language'] == []


def test_a_local_feed_is_resolved_by_name(app, db_session, monkeypatch):
    """make_feed always sets `ap_id`, so only a make_local_feed feed is found here."""
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['type'] == 'Feed'


def test_a_two_segment_feed_path_joins_the_owner_into_the_name(app, db_session, monkeypatch):
    """`/f/<actor>/<feed_owner>` joins the two segments with a '/', so the feed's stored name contains the slash."""
    seed_actors()
    make_local_feed('news/alice', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['type'] == 'Feed'


def test_a_remote_feed_refuses_an_activitypub_request(app, db_session, monkeypatch):
    seed_actors()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news@peer.example', accept=AP_ACCEPT)

    assert response.status_code == 400


def test_a_remote_feed_serves_html_to_a_browser(app, db_session, monkeypatch):
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.ap_id = 'news@peer.example'
    db.session.commit()
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news@peer.example', accept='text/html')

    assert response.status_code == 200
    assert len(calls['show_feed']) == 1


def test_a_banned_remote_feed_is_not_found(app, db_session, monkeypatch):
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.ap_id = 'news@peer.example'
    feed.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news@peer.example', accept='text/html')

    assert response.status_code == 404


def test_a_banned_local_feed_is_not_found(app, db_session, monkeypatch):
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_a_non_public_feed_refuses_an_activitypub_request(app, db_session, monkeypatch):
    """A private feed answers as a feed that does not exist, since a 403 would tell that it does."""
    seed_actors()
    make_local_feed('news', public=False)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_a_non_public_feed_is_404_to_a_stranger_before_its_page(app, db_session, monkeypatch):
    """A browser that may not read it gets the missing feed's 404 before show_feed runs. Its owner and members still get
    the page: tests/test_feed_private_oracle.py."""
    seed_actors()
    make_local_feed('news', public=False)
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept='text/html')

    assert response.status_code == 404
    assert calls['show_feed'] == []


def test_an_unknown_feed_is_404(app, db_session, monkeypatch):
    seed_actors()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/nosuch', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_the_feed_document_carries_its_federation_contract(app, db_session, monkeypatch):
    """The fields a remote instance needs to store the feed, deliver to it and check its signatures."""
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.public_key = 'FEEDKEY'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    data = response.json
    assert data['id'] == 'https://test.piefed.local/f/news'
    assert data['inbox'] == 'https://test.piefed.local/f/news/inbox'
    assert data['following'] == 'https://test.piefed.local/f/news/following'
    assert data['endpoints']['sharedInbox'] == 'https://test.piefed.local/inbox'
    assert data['publicKey']['publicKeyPem'] == 'FEEDKEY'


def test_the_feed_response_varies_on_accept(app, db_session, monkeypatch):
    """As for a community, a shared cache must not serve the JSON to a browser."""
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=300'
    assert 'rel="alternate"' in response.headers['Link']
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def test_a_local_feed_with_a_non_null_ap_id_is_not_found(app, db_session, monkeypatch):
    """As for a community: make_local_feed leaves `ap_id` None, so it is set here to show that the local lookup asks for
    None."""
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.ap_id = 'news@test.piefed.local'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 404


def _seed_file():
    """An empty File row, because icon and image ids are foreign keys."""
    from app.models import File
    file = File()
    db.session.add(file)
    db.session.commit()
    return file


def test_an_absolute_feed_icon_url_is_used_as_is(app, db_session, monkeypatch):
    seed_actors()
    icon_file = _seed_file()
    feed = make_local_feed('news', public=True)
    feed.icon_id = icon_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(feed), 'icon_image',
                        lambda self, size='default': 'https://cdn.example/icon.png')

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon'] == {'type': 'Image', 'url': 'https://cdn.example/icon.png'}


def test_a_relative_feed_icon_url_is_prefixed_with_the_server_url(app, db_session, monkeypatch):
    seed_actors()
    icon_file = _seed_file()
    feed = make_local_feed('news', public=True)
    feed.icon_id = icon_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(feed), 'icon_image',
                        lambda self, size='default': '/static/icon.png')

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon']['url'] == 'https://test.piefed.local/static/icon.png'


def test_an_absolute_feed_header_url_is_used_as_is(app, db_session, monkeypatch):
    seed_actors()
    header_file = _seed_file()
    feed = make_local_feed('news', public=True)
    feed.image_id = header_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(feed), 'header_image', lambda self: 'https://cdn.example/h.png')

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image'] == {'type': 'Image', 'url': 'https://cdn.example/h.png'}


def test_a_relative_feed_header_url_is_prefixed(app, db_session, monkeypatch):
    seed_actors()
    header_file = _seed_file()
    feed = make_local_feed('news', public=True)
    feed.image_id = header_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(feed), 'header_image', lambda self: '/static/h.png')

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image']['url'] == 'https://test.piefed.local/static/h.png'


def test_a_feed_with_no_icon_omits_the_key(app, db_session, monkeypatch):
    """`Feed.icon_image()` answers a placeholder for a feed with no icon, so without the route's own check the document
    would advertise the placeholder."""
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'icon' not in response.json


def test_a_feed_with_no_header_image_omits_the_key(app, db_session, monkeypatch):
    """`Feed.header_image()` answers '' for a feed with no image, so without the route's own check the document would
    advertise that."""
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'image' not in response.json


def test_a_feed_description_adds_summary_and_source(app, db_session, monkeypatch):
    seed_actors()
    feed = make_local_feed('news', public=True)
    feed.description_html = '<p>News</p>'
    feed.description = 'News'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['summary'] == '<p>News</p>'
    assert response.json['source'] == {'content': 'News', 'mediaType': 'text/markdown'}


def test_a_feed_without_a_description_omits_both_keys(app, db_session, monkeypatch):
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'summary' not in response.json
    assert 'source' not in response.json


def test_a_feeds_child_feeds_are_listed_by_profile_id(app, db_session, monkeypatch):
    seed_actors()
    parent = make_local_feed('news', public=True)
    child = make_local_feed('sports', public=True)
    child.parent_feed_id = parent.id
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert child.ap_profile_id in response.json['childFeeds']


def test_a_childless_feed_lists_no_child_feeds(app, db_session, monkeypatch):
    """The key is always present."""
    seed_actors()
    make_local_feed('news', public=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/f/news', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['childFeeds'] == []


def test_a_head_request_for_an_activitypub_client_returns_an_empty_json_body(app, db_session, monkeypatch):
    """The branch for HEAD sets no Cache-Control, unlike a GET. Werkzeug empties the body of any HEAD response, so the
    missing header is the only proof that the branch answered."""
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    with app.test_client() as client:
        response = client.head('/u/alice', headers={'Accept': AP_ACCEPT})

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert 'Cache-Control' not in response.headers


def test_a_head_request_from_a_browser_returns_an_empty_string(app, db_session, monkeypatch):
    """`show_profile` must not run."""
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    calls = _double_the_renderers(monkeypatch)

    with app.test_client() as client:
        response = client.head('/u/alice', headers={'Accept': 'text/html'})

    assert response.status_code == 200
    assert calls['show_profile'] == []


@pytest.mark.parametrize('flag', ['deleted', 'banned'])
def test_a_browser_head_for_a_gone_remote_user_agrees_with_the_get(app, db_session, monkeypatch, flag):
    """A GET is a 404 from `show_profile`'s own guard, which the HEAD branch never reaches. The anoobis cookie and a
    public site let the GET past its redirects to that guard."""
    site, instance = seed_actors()
    site.private_instance = False
    remote = make_user(instance, 'bob')
    setattr(remote, flag, True)
    db.session.commit()
    monkeypatch.setattr(activitypub_routes, 'resolve_remote_handle', lambda actor: None)

    with app.test_client() as client:
        client.set_cookie('anoobis', 'passed')
        got = client.get('/u/bob@peer.example', headers={'Accept': 'text/html'})
        head = client.head('/u/bob@peer.example', headers={'Accept': 'text/html'})

    assert (got.status_code, head.status_code) == (404, 404)


def test_a_user_is_resolved_by_ap_profile_id_when_the_name_does_not_match(app, db_session, monkeypatch):
    """The user_name differs from the path, so only the `ap_profile_id` fallback can find the user. The id in the
    document comes from the row, so it proves which one was found."""
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.ap_profile_id = 'https://test.piefed.local/u/bob'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/bob', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['id'] == 'https://test.piefed.local/u/alice'


def test_a_browser_request_for_a_user_reaches_show_profile(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user_id = user.id
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept='text/html')

    assert response.status_code == 200
    assert len(calls['show_profile']) == 1
    assert calls['show_profile'][0].id == user_id


def test_a_remote_user_refuses_an_activitypub_request(app, db_session, monkeypatch):
    """A remote user's document would carry this site's sharedInbox and attributionDomains. It is refused even though
    the row exists."""
    site, instance = seed_actors()
    make_user(instance, 'wakko')
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/wakko@peer.example', accept=AP_ACCEPT)

    assert response.status_code == 400


def test_a_remote_user_still_serves_html_to_a_browser(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user_id = make_user(instance, 'wakko').id
    calls = _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/wakko@peer.example', accept='text/html')

    assert response.status_code == 200
    assert calls['show_profile'][0].id == user_id


@pytest.mark.parametrize('flag', ['deleted', 'banned'])
def test_a_deleted_or_banned_remote_user_is_not_served_on_either_path(app, db_session, flag):
    """The remote lookup does not filter on `deleted` or `banned`: ActivityPub requests for a remote handle are refused
    before it, and `show_profile` answers 404 to an anonymous viewer."""
    site, instance = seed_actors()
    site.private_instance = False        # show_profile is login_required_if_private_instance
    user = make_user(instance, 'wakko')
    setattr(user, flag, True)
    db.session.commit()

    assert profile_get(app, '/u/wakko@peer.example', accept=AP_ACCEPT).status_code == 400
    assert profile_get(app, '/u/wakko@peer.example', accept='text/html').status_code == 404


def test_a_bot_user_is_typed_as_a_service(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.bot = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['type'] == 'Service'


def test_a_non_bot_user_is_typed_as_a_person(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.bot = False
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['type'] == 'Person'


def test_the_user_document_carries_its_federation_contract(app, db_session, monkeypatch):
    """The fields a remote instance needs to store the user, deliver to them and check their signatures. The id is
    `user.public_url()`."""
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.public_key = 'USERKEY'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    data = response.json
    assert data['id'] == 'https://test.piefed.local/u/alice'
    assert data['inbox'] == 'https://test.piefed.local/u/alice/inbox'
    assert data['outbox'] == 'https://test.piefed.local/u/alice/outbox'
    assert data['endpoints']['sharedInbox'] == 'https://test.piefed.local/inbox'
    assert data['publicKey']['id'] == 'https://test.piefed.local/u/alice#main-key'
    assert data['publicKey']['publicKeyPem'] == 'USERKEY'


def test_the_user_response_headers_are_set(app, db_session, monkeypatch):
    """As for a community, a shared cache must not serve the JSON to a browser."""
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'public, max-age=300'
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'
    assert 'rel="alternate"' in response.headers['Link']


def test_a_users_title_becomes_their_display_name(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.title = 'Alice A. Cooper'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['name'] == 'Alice A. Cooper'


def test_a_user_without_a_title_is_named_by_their_username(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.title = None
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['name'] == 'alice'


def test_a_user_manually_approving_followers_reports_it(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.ap_manually_approves_followers = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['manuallyApprovesFollowers'] is True


def test_a_user_not_manually_approving_followers_reports_false(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.ap_manually_approves_followers = False
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['manuallyApprovesFollowers'] is False


def test_an_absolute_user_avatar_url_is_used_as_is(app, db_session, monkeypatch):
    """The avatar goes out under the same `icon` key as a community's or a feed's icon."""
    site, instance = seed_actors()
    avatar_file = _seed_file()
    user = make_user(instance, 'alice', local=True)
    user.avatar_id = avatar_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(user), 'avatar_image',
                        lambda self: 'https://cdn.example/a.png')

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon'] == {'type': 'Image', 'url': 'https://cdn.example/a.png'}


def test_a_relative_user_avatar_url_is_prefixed_with_the_server_url(app, db_session, monkeypatch):
    site, instance = seed_actors()
    avatar_file = _seed_file()
    user = make_user(instance, 'alice', local=True)
    user.avatar_id = avatar_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(user), 'avatar_image',
                        lambda self: '/static/a.png')

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['icon']['url'] == 'https://test.piefed.local/static/a.png'


def test_a_user_with_no_avatar_omits_the_icon_key(app, db_session, monkeypatch):
    """`User.avatar_image()` answers '' for a user with no avatar, so without the route's own check the document would
    advertise that."""
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'icon' not in response.json


def test_an_absolute_user_cover_url_is_used_as_is(app, db_session, monkeypatch):
    """The cover goes out as `image`."""
    site, instance = seed_actors()
    cover_file = _seed_file()
    user = make_user(instance, 'alice', local=True)
    user.cover_id = cover_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(user), 'cover_image', lambda self: 'https://cdn.example/c.png')

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image'] == {'type': 'Image', 'url': 'https://cdn.example/c.png'}


def test_a_relative_user_cover_url_is_prefixed(app, db_session, monkeypatch):
    site, instance = seed_actors()
    cover_file = _seed_file()
    user = make_user(instance, 'alice', local=True)
    user.cover_id = cover_file.id
    db.session.commit()
    _double_the_renderers(monkeypatch)
    monkeypatch.setattr(type(user), 'cover_image', lambda self: '/static/c.png')

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['image']['url'] == 'https://test.piefed.local/static/c.png'


def test_a_user_with_no_cover_omits_the_image_key(app, db_session, monkeypatch):
    """As for the avatar: `User.cover_image()` answers '' too."""
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'image' not in response.json


def test_a_user_without_an_about_omits_summary_and_source(app, db_session, monkeypatch):
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'summary' not in response.json
    assert 'source' not in response.json


def test_a_user_about_adds_summary_and_source(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.about_html = '<p>Hello</p>'
    user.about = 'Hello'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['summary'] == '<p>Hello</p>'
    assert response.json['source'] == {'content': 'Hello', 'mediaType': 'text/markdown'}


def test_a_user_matrix_id_is_included(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.matrix_user_id = '@alice:matrix.example'
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert response.json['matrixUserId'] == '@alice:matrix.example'


def test_user_extra_fields_become_property_value_attachments(app, db_session, monkeypatch):
    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    from app.models import UserExtraField
    field = UserExtraField(label='Website', text='https://example.com')
    user.extra_fields.append(field)
    db.session.commit()
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    # A link goes out as Mastodon writes one, an <a> with rel="me", so a Mastodon server can verify it; text is escaped.
    assert {'type': 'PropertyValue', 'name': 'Website',
            'value': '<a href="https://example.com" rel="me nofollow noopener noreferrer" target="_blank">example.com</a>'} \
        in response.json['attachment']
    assert response.json['featured'] == f"{response.json['id']}/featured"


def test_a_user_without_extra_fields_has_no_attachment_key(app, db_session, monkeypatch):
    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 200
    assert 'attachment' not in response.json


def test_the_same_user_resolves_identically_on_two_successive_requests(app, db_session, monkeypatch):
    """The document depends on the URL and the database only: a visitor and a signed-in admin get the same one. The
    second request's caller is checked, as Flask-Login would otherwise keep the first one's."""
    from flask_login import current_user
    from app.models import User
    from tests.conftest import forget_login

    site, instance = seed_actors()
    make_user(instance, 'alice', local=True)
    _double_the_renderers(monkeypatch)

    first = profile_get(app, '/u/alice', accept=AP_ACCEPT)
    assert first.status_code == 200

    admin = User.query.filter_by(user_name='communityowner').first()
    assert admin.id == 1
    assert admin.is_admin()

    forget_login()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin.id)
            sess['_fresh'] = True
        second = client.get('/u/alice', headers={'Accept': AP_ACCEPT})
        assert current_user.id == admin.id

    assert second.status_code == 200
    assert second.json == first.json


def test_a_deleted_user_profile_is_not_served(app, db_session, monkeypatch):
    """Webfinger refuses a deleted user as well. The row is asserted to exist first, so that the refusal cannot be a
    lookup that found nobody."""
    from app.models import User

    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.deleted = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    assert User.query.filter_by(user_name='alice', ap_id=None).first() is not None

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    # ActivityPub peers get a 410 Tombstone, not a 404.
    assert response.status_code == 410
    assert response.json['type'] == 'Tombstone'


def test_a_banned_user_profile_is_not_served(app, db_session, monkeypatch):
    """The row is asserted to exist, as above."""
    from app.models import User

    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    assert User.query.filter_by(user_name='alice', ap_id=None).first() is not None

    response = profile_get(app, '/u/alice', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_a_deleted_user_is_not_served_through_the_ap_profile_id_fallback(app, db_session, monkeypatch):
    """The user_name does not match the path, so only the `ap_profile_id` fallback can find the row, and that query has
    its own `deleted` and `banned` filters. The same setup with neither flag set is served (see
    test_a_user_is_resolved_by_ap_profile_id_when_the_name_does_not_match)."""
    from app.models import User

    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.ap_profile_id = 'https://test.piefed.local/u/bob'
    user.deleted = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    assert User.query.filter_by(ap_profile_id='https://test.piefed.local/u/bob',
                                ap_id=None).first() is not None

    response = profile_get(app, '/u/bob', accept=AP_ACCEPT)

    assert response.status_code == 404


def test_a_banned_user_is_not_served_through_the_ap_profile_id_fallback(app, db_session, monkeypatch):
    """As above, for the fallback's `banned` filter."""
    from app.models import User

    site, instance = seed_actors()
    user = make_user(instance, 'alice', local=True)
    user.ap_profile_id = 'https://test.piefed.local/u/bob'
    user.banned = True
    db.session.commit()
    _double_the_renderers(monkeypatch)

    assert User.query.filter_by(ap_profile_id='https://test.piefed.local/u/bob',
                                ap_id=None).first() is not None

    response = profile_get(app, '/u/bob', accept=AP_ACCEPT)

    assert response.status_code == 404
