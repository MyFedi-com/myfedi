"""Three small modules: the LibreTranslate client (app/translation.py), the sidebar lists and page context helpers
(app/main/util.py), and the enhanced-images markdown extra (app/markdown_extras.py).
"""
import pytest
from datetime import timedelta
from unittest.mock import patch

import httpx
from flask_login import login_user

from app import db
from app.main.util import (_base_list_communities_context, reload_url,
                           sidebar_active_communities, sidebar_new_communities,
                           sidebar_new_instances, sidebar_upcoming_events)
from app.models import BannedInstances, Community, Site, utcnow
from app.translation import LibreTranslateAPI
from tests.factories import (make_community, make_community_ban, make_community_block,
                             make_instance, make_instance_block, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')



@pytest.mark.parametrize('given, expected', [
    (None, 'https://translate.terraprint.co/'),
    ('https://lt.example', 'https://lt.example/'),
    ('https://lt.example/', 'https://lt.example/'),
    ('https://lt.example/sub', 'https://lt.example/sub/'),
])
def test_the_endpoint_always_ends_in_a_slash(given, expected):
    """Every method builds its URL as `self.url + "translate"`, so a base without the slash would name another host."""
    assert LibreTranslateAPI(given).url == expected


def test_an_empty_url_is_refused():
    """The check is a bare `assert`, so under `python -O` the same input raises IndexError instead."""
    with pytest.raises(AssertionError):
        LibreTranslateAPI('')


def test_a_translation_returns_only_the_translated_text(app, http_mock):
    """The extra key shows that the whole document is not what comes back."""
    route = http_mock.post('https://lt.example/translate').respond(
        200, json={'translatedText': 'Hola', 'alternatives': ['Buenas']})

    result = LibreTranslateAPI('https://lt.example').translate('Hello', 'en', 'es')

    assert result == 'Hola'
    assert route.calls.last.request.content == b'q=Hello&source=en&target=es'


def test_a_translation_uses_the_documented_default_languages(app, http_mock):
    route = http_mock.post('https://lt.example/translate').respond(
        200, json={'translatedText': 'Hola'})

    LibreTranslateAPI('https://lt.example').translate('Hello')

    assert b'source=en' in route.calls.last.request.content
    assert b'target=es' in route.calls.last.request.content


def test_a_detection_returns_the_whole_document(app, http_mock):
    """Unlike `translate`, `detect` returns the parsed body: a list of candidates with confidences."""
    http_mock.post('https://lt.example/detect').respond(
        200, json=[{'confidence': 0.6, 'language': 'en'}])

    result = LibreTranslateAPI('https://lt.example').detect('Hello World')

    assert result == [{'confidence': 0.6, 'language': 'en'}]


def test_the_language_list_is_fetched_with_get_not_post(app, http_mock):
    route = http_mock.get('https://lt.example/languages').respond(
        200, json=[{'code': 'en', 'name': 'English'}])

    result = LibreTranslateAPI('https://lt.example').languages()

    assert result == [{'code': 'en', 'name': 'English'}]
    assert route.calls.last.request.method == 'GET'


@pytest.mark.parametrize('method, verb, path, body', [
    ('translate', 'post', 'translate', {'translatedText': 'Hola'}),
    ('detect', 'post', 'detect', []),
    ('languages', 'get', 'languages', []),
])
def test_an_api_key_is_sent_when_one_is_configured(app, http_mock, method, verb, path,
                                                   body):
    """One row for each method, because each builds its parameters separately."""
    route = getattr(http_mock, verb)(f'https://lt.example/{path}').respond(200, json=body)
    client = LibreTranslateAPI('https://lt.example', api_key='secret')

    getattr(client, method)('Hello') if method != 'languages' else client.languages()

    request = route.calls.last.request
    sent = request.content if verb == 'post' else str(request.url).encode()
    assert b'api_key=secret' in sent


@pytest.mark.parametrize('method, verb, path, body', [
    ('translate', 'post', 'translate', {'translatedText': 'Hola'}),
    ('detect', 'post', 'detect', []),
    ('languages', 'get', 'languages', []),
])
def test_no_api_key_is_sent_when_none_is_configured(app, http_mock, method, verb, path,
                                                    body):
    """An unconditional key would send `api_key=None` to a public endpoint."""
    route = getattr(http_mock, verb)(f'https://lt.example/{path}').respond(200, json=body)
    client = LibreTranslateAPI('https://lt.example')

    getattr(client, method)('Hello') if method != 'languages' else client.languages()

    request = route.calls.last.request
    sent = request.content if verb == 'post' else str(request.url).encode()
    assert b'api_key' not in sent


@pytest.mark.parametrize('method, verb, path', [
    ('translate', 'post', 'translate'),
    ('detect', 'post', 'detect'),
    ('languages', 'get', 'languages'),
])
def test_an_error_from_the_endpoint_is_raised_not_swallowed(app, http_mock, method,
                                                            verb, path):
    """The caller could not tell a swallowed error from "nothing to translate"."""
    getattr(http_mock, verb)(f'https://lt.example/{path}').respond(503)
    client = LibreTranslateAPI('https://lt.example')

    with pytest.raises(httpx.HTTPStatusError):
        getattr(client, method)('Hello') if method != 'languages' else client.languages()


def test_the_request_timeout_is_passed_through(app, http_mock):
    """The timeout keeps a slow translation service from holding a request open. It is asserted at the call rather than
    by timing.
    """
    http_mock.post('https://lt.example/translate').respond(200, json={'translatedText': 'x'})

    with patch('app.translation.httpx_client.post',
               wraps=__import__('app').translation.httpx_client.post) as post:
        LibreTranslateAPI('https://lt.example').translate('Hello', timeout=5)

    assert post.call_args.kwargs['timeout'] == 5



def _seed():
    """The local instance and an ordinary user, alice. Id 1 goes to another user, because id 1 is always an admin."""
    instance = make_instance('test.piefed.local', software='piefed')
    burn = make_user(instance, 'burnseat', local=True)
    assert burn.id == 1
    alice = make_user(instance, 'alice', local=True)
    db.session.commit()
    return instance, alice


def _with_site():
    """Put Site on `g`, which a before_request hook does in a real request and `test_request_context` does not."""
    from flask import g

    g.site = db.session.get(Site, 1)
    return g.site


def _listable(name, **kwargs):
    """A community that both sidebar lists return: they ask for `show_all`, which make_community leaves at the column
    default.
    """
    community = make_community(name)
    community.show_all = True
    community.last_active = utcnow()
    community.created_at = utcnow()
    for key, value in kwargs.items():
        setattr(community, key, value)
    db.session.commit()
    return community


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_an_anonymous_reader_sees_the_unfiltered_list(app, db_session, listing):
    _seed()
    _listable('microblogs')

    result = listing(0)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_a_reader_banned_from_a_community_is_not_offered_it(app, db_session, listing):
    instance, alice = _seed()
    _listable('microblogs')
    barred = _listable('barred')
    make_community_ban(alice, barred)
    db.session.commit()

    result = listing(alice.id)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_a_community_the_reader_blocked_is_not_offered(app, db_session, listing):
    instance, alice = _seed()
    _listable('microblogs')
    blocked = _listable('blockedcomm')
    make_community_block(alice, blocked)
    db.session.commit()

    result = listing(alice.id)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_a_community_on_a_blocked_instance_is_not_offered(app, db_session, listing):
    instance, alice = _seed()
    _listable('microblogs')
    peer = make_instance('peer.example', software='lemmy')
    elsewhere = _listable('elsewhere')
    elsewhere.instance_id = peer.id
    db.session.commit()
    make_instance_block(alice, peer)
    db.session.commit()

    result = listing(alice.id)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_a_reader_who_has_blocked_nothing_sees_everything(app, db_session, listing):
    instance, alice = _seed()
    _listable('microblogs')
    _listable('another')

    result = listing(alice.id)

    assert sorted(c.name for c in result) == ['another', 'microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
@pytest.mark.parametrize('column', ['banned', 'nsfw', 'nsfl', 'private'])
def test_a_community_the_sidebar_never_shows(app, db_session, listing, column):
    instance, alice = _seed()
    _listable('microblogs')
    _listable('hidden', **{column: True})

    result = listing(alice.id)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_a_community_that_has_not_asked_to_be_listed_is_not(app, db_session, listing):
    instance, alice = _seed()
    _listable('microblogs')
    quiet = make_community('quiet')
    quiet.show_all = False
    quiet.last_active = utcnow()
    db.session.commit()

    result = listing(alice.id)

    assert [c.name for c in result] == ['microblogs']


@pytest.mark.parametrize('listing', [sidebar_active_communities, sidebar_new_communities])
def test_the_sidebar_stops_at_five(app, db_session, listing):
    instance, alice = _seed()
    for index in range(7):
        _listable(f'community{index}')

    assert len(listing(alice.id)) == 5


def test_only_recently_created_communities_are_new(app, db_session):
    """Only a 30-day cutoff and the sort separate the new list from the active one."""
    instance, alice = _seed()
    _listable('recent')
    old = _listable('ancient')
    old.created_at = utcnow() - timedelta(days=31)
    db.session.commit()

    assert [c.name for c in sidebar_new_communities(alice.id)] == ['recent']
    assert sorted(c.name for c in sidebar_active_communities(alice.id)) == ['ancient', 'recent']


def test_the_new_instance_list_shows_only_live_unbanned_piefed_peers(app, db_session):
    _seed()
    make_instance('wanted.example', software='piefed')
    make_instance('gone.example', software='piefed').gone_forever = True
    make_instance('dormant.example', software='piefed').dormant = True
    make_instance('lemmy.example', software='lemmy')
    make_instance('banned.example', software='piefed')
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()

    result = sidebar_new_instances()
    domains = [i.domain for i in result]

    assert 'wanted.example' in domains
    for disqualified in ['gone.example', 'dormant.example', 'lemmy.example',
                         'banned.example']:
        assert disqualified not in domains


def test_upcoming_events_are_future_undeleted_and_published(app, db_session):
    from sqlalchemy import text

    instance, alice = _seed()
    community = _listable('microblogs')
    soon = make_post(community, alice, ap_id='https://test.piefed.local/post/soon',
                     title='soon')
    past = make_post(community, alice, ap_id='https://test.piefed.local/post/past',
                     title='past')
    deleted = make_post(community, alice, ap_id='https://test.piefed.local/post/deleted',
                        title='deleted')
    deleted.deleted = True
    unreviewed = make_post(community, alice,
                           ap_id='https://test.piefed.local/post/unreviewed',
                           title='unreviewed')
    unreviewed.status = 0
    db.session.commit()
    for post, start in [(soon, utcnow() + timedelta(days=1)),
                        (past, utcnow() - timedelta(days=1)),
                        (deleted, utcnow() + timedelta(days=1)),
                        (unreviewed, utcnow() + timedelta(days=1))]:
        db.session.execute(text('INSERT INTO "event" (post_id, start) VALUES (:p, :s)'),
                           {'p': post.id, 's': start})
    db.session.commit()

    result = sidebar_upcoming_events('false')   # nothing hidden: the condition is hidden_here_sql's

    assert [row[1] for row in result] == ['soon']



@pytest.mark.parametrize('role, can_create_local, can_add_remote', [
    ('admin', True, True),
    ('staff', False, True),     # only admins create local communities
    ('ordinary', False, False),
])
def test_the_community_list_context_names_the_readers_powers(app, db_session, role,
                                                             can_create_local, can_add_remote):
    """The template shows "create a community" and "add a remote community" by these."""
    from tests.factories import admin_role, staff_role

    instance, alice = _seed()
    if role in ('admin', 'staff'):
        alice.roles.append(admin_role() if role == 'admin' else staff_role())
        db.session.commit()

    with app.test_request_context('/'):
        _with_site()
        login_user(alice)
        context = _base_list_communities_context()

    assert context['can_create_local'] is can_create_local
    assert context['can_add_remote'] is can_add_remote


def test_the_community_list_context_for_an_anonymous_reader(app, db_session):
    _seed()
    with app.test_request_context('/'):
        _with_site()
        context = _base_list_communities_context()

    assert context['can_create_local'] is False
    assert context['can_add_remote'] is False
    assert context['joined_communities'] == []
    assert context['pending_communities'] == []


def test_the_community_list_context_carries_the_sites_creation_policy(app, db_session):
    _seed()
    site = db.session.get(Site, 1)
    site.community_creation_admin_only = True
    db.session.commit()

    with app.test_request_context('/'):
        _with_site()
        context = _base_list_communities_context()

    assert context['create_admin_only'] is True
    assert context['default_user_add_remote'] is True


@pytest.mark.parametrize('authenticated, sort, expected', [
    (True, 'new', '/home/new/subscribed?fragment=1'),
    (True, 'top', '/home/top/subscribed?fragment=1'),
    (True, 'top_12h', '/home/top_12h/subscribed?fragment=1'),
    (True, 'hot', ''),
    (True, 'active', ''),
    (False, 'new', ''),
])
def test_the_reload_url_is_offered_only_for_the_sorts_that_need_it(app, db_session,
                                                                   authenticated, sort,
                                                                   expected):
    instance, alice = _seed()
    with app.test_request_context('/'):
        if authenticated:
            login_user(alice)

        assert reload_url(sort, 'subscribed') == expected



def _markdown_with_enhanced_images(text):
    """Render through the real pipeline: markdown2 with the extra, then the post-processor. The alt text must contain `
    :: `, or the extra does not engage and the test proves nothing.
    """
    import markdown2
    from app.markdown_extras import apply_enhanced_image_attributes

    md = markdown2.Markdown(extras={'enhanced-images': True})
    return apply_enhanced_image_attributes(md.convert(text), md)


def test_an_image_marker_with_no_usable_id_is_left_alone():
    """The substitution finds any `data-enhanced-img=`, but reading the id needs at least one character in it."""
    from app.markdown_extras import apply_enhanced_image_attributes

    md = type('FakeMd', (), {'_enhanced_images_attrs': {}})()
    html = '<img data-enhanced-img="" src="https://example.com/a.png"/>'

    assert apply_enhanced_image_attributes(html, md) == html


def test_html_is_returned_untouched_when_nothing_was_enhanced():
    """Most bodies have no enhanced image, and then the markdown instance has no attribute store."""
    from app.markdown_extras import apply_enhanced_image_attributes

    html = '<p>no images here</p>'

    assert apply_enhanced_image_attributes(html, object()) == html


def test_a_titled_image_with_one_url_keeps_its_title_and_gains_no_anchor():
    """The comma in the title must not be read as separating two urls."""
    result = _markdown_with_enhanced_images(
        '![A cat :: width=200px](cat.jpg "Tabby, sleeping")')

    assert 'src="cat.jpg"' in result
    assert '<a href=' not in result


def test_a_trailing_comma_makes_an_empty_full_size_url():
    result = _markdown_with_enhanced_images('![A cat :: width=200px](cat.jpg,)')

    assert 'src="cat.jpg"' in result
    assert '<a href=' not in result


def test_the_comma_split_always_yields_two_parts():
    """Why the extra needs no check on the number of urls: splitting a string that contains a comma, once, always gives
    two.
    """
    for value in ['cat.jpg,', ',', 'a,b', 'a,b,c', ',,']:
        assert len(value.split(',', 1)) == 2


def test_a_thumbnail_with_a_full_size_url_is_wrapped_in_an_anchor():
    """The positive control for the tests above that expect no anchor."""
    result = _markdown_with_enhanced_images(
        '![A cat :: width=200px](thumb.jpg, full.jpg)')

    assert '<a href="full.jpg">' in result
    assert 'src="thumb.jpg"' in result
