"""The C2S person reads and the owner's own profile, stage 19 (spec docs/superpowers/specs/2026-12-23-c2s-profiles-design.md
§5): the owner reads a person as this server knows them, with their posts and comments, and edits their own display
name and about text through the outbox (P1-P6)."""
import json
from itertools import count
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
import app.activitypub.c2s as c2s
import app.activitypub.c2s_reading as c2s_reading
from app import db
from app.activitypub import reader_media
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.activitypub.util import create_activity_of
from app.models import File, Site, User
from app.oauth_server import tokens
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
BASE = 'https://test.piefed.local'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):   # a person is never fetched (P2: as this server knows them)
        raise AssertionError('the C2S API fetched an actor')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    federated = []
    monkeypatch.setattr(c2s, 'federate_profile', lambda user: federated.append(user.id))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'profme', local=True, with_keys=True)
    other = make_user(None, 'profother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'{BASE}/u/{person.user_name}'
    other.profile_community_posts = other.profile_comments = True   # their profile shows both (off by default)
    db.session.commit()
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    accounts, _refresh = tokens.issue_token(registered, me, 'write:accounts')
    writes, _refresh = tokens.issue_token(registered, me, 'write:statuses')
    return {'me': me, 'other': other, 'app': registered, 'statuses': statuses, 'accounts': accounts,
            'writes': writes, 'client': app.test_client(), 'federated': federated,
            'community': make_community('profcooking')}


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _id(person) -> str:
    return quote(person.public_url(), safe='')


def _path(world, suffix, person, query='') -> str:
    return f"/u/{world['me'].user_name}/{suffix}?id={_id(person)}{query}"


def _read(world, person, token=None):
    return _get(world, _path(world, 'person', person), token or world['statuses'])


def _all(world, suffix, person) -> list[dict]:
    seen, query = [], '&page=true'
    while True:
        response = _get(world, _path(world, suffix, person, query), world['statuses'])
        assert response.status_code == 200, response.get_data(as_text=True)
        page = response.get_json()
        seen += page['orderedItems']
        if 'next' not in page:
            return seen
        assert page['next'].startswith(f"{world['me'].public_url()}/{suffix}?id={_id(person)}&page=true&max_id=")
        query = page['next'].split(_id(person), 1)[1]


def _post(world, author, **columns):
    post = make_post(world['community'], author, ap_id=f'{BASE}/post/prof{next(_SERIAL)}')
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def _comment(post, author, **columns):
    reply = make_post_reply(post, author)
    reply.ap_id = f'{BASE}/comment/prof{next(_SERIAL)}'
    for column, value in columns.items():
        setattr(reply, column, value)
    db.session.commit()
    return reply


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['accounts']}"})


def _profile(world, token=None, **fields):
    return _send(world, {'type': 'Update', 'object': {'type': 'Person', 'id': world['me'].public_url(), **fields}},
                 token)


def _fresh(user) -> User:
    db.session.expire_all()
    return db.session.get(User, user.id)


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _image(path) -> File:
    file = File(file_path=path)
    db.session.add(file)
    db.session.commit()
    return file


# ------------------------------------------------------------------------------------------------------------- P1


def test_the_actor_names_the_person_read_and_defines_its_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['person'] == f"{document['id']}/person"
    assert document['person'] not in document['streams']
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['person'] == {'@id': 'c2s:person', '@type': '@id'}
    assert terms['posts']['@type'] == terms['comments']['@type'] == '@id'


def test_secure_modes_minimal_document_keeps_the_person_read(world):
    assert 'person' in MINIMAL_ACTOR_FIELDS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['person'] == f"{document['id']}/person"


# ------------------------------------------------------------------------------------------------------------- P2


def test_a_person_with_their_names_about_text_page_and_lists(world):
    other = world['other']
    other.title = 'Other Person'
    other.about, other.about_html = 'Hello *there*', '<p>Hello <em>there</em></p>'
    db.session.commit()
    response = _read(world, other)
    assert response.status_code == 200
    document = response.get_json()
    assert document['@context'][-1]['person'] == {'@id': 'c2s:person', '@type': '@id'}
    del document['@context']
    me = world['me'].public_url()
    assert document == {'type': 'Person', 'id': other.public_url(), 'preferredUsername': 'profother',
                        'name': 'Other Person', 'summary': '<p>Hello <em>there</em></p>',
                        'url': f'{BASE}/u/profother',
                        'posts': f"{me}/person/posts?id={_id(other)}", 'comments': f"{me}/person/comments?id={_id(other)}"}


def test_a_bare_person_has_no_name_summary_or_pictures_and_a_bot_is_a_service(world):
    other = world['other']
    document = _read(world, other).get_json()
    assert not {'name', 'summary', 'icon', 'image', 'source'} & set(document)
    other.bot = True
    db.session.commit()
    assert _read(world, other).get_json()['type'] == 'Service'


def test_pictures_are_this_servers_copies_else_left_out(world):
    other = world['other']
    other.avatar_id = _image('/static/media/users/prof-avatar.png').id
    other.cover_id = _image('/static/media/users/prof-cover.png').id
    db.session.commit()
    document = _read(world, other).get_json()
    assert document['icon'] == {'type': 'Image', 'url': f'{BASE}/static/media/users/prof-avatar.png'}
    assert document['image'] == {'type': 'Image', 'url': f'{BASE}/static/media/users/prof-cover.png'}
    db.session.get(File, other.cover_id).file_path = None   # no copy here: left out (M2)
    db.session.get(File, other.cover_id).source_url = 'https://elsewhere.example/cover.png'
    db.session.commit()
    assert 'image' not in _read(world, other).get_json()


def test_a_silenced_persons_about_text_is_left_out(world):
    other = world['other']
    other.about, other.about_html, other.ban_posts = 'Spam', '<p>Spam</p>', True
    db.session.commit()
    assert 'summary' not in _read(world, other).get_json()


def test_the_owners_own_person_carries_the_about_texts_markdown(world):
    me = world['me']
    me.about, me.about_html = 'I *cook*', '<p>I <em>cook</em></p>'
    db.session.commit()
    document = _read(world, me).get_json()
    assert document['source'] == {'content': 'I *cook*', 'mediaType': 'text/markdown'}
    me.about = None
    db.session.commit()
    assert _read(world, me).get_json()['source'] == {'content': '', 'mediaType': 'text/markdown'}
    assert 'source' not in _read(world, world['other']).get_json()


def test_a_remote_person_this_server_knows(world):
    remote = make_user(make_instance('profremote.example'), 'remoteprof')
    document = _read(world, remote).get_json()
    assert document['id'] == remote.public_url() and document['url'] == f'{BASE}/u/{remote.link()}'


@pytest.mark.parametrize('change', ['deleted', 'banned'])
def test_a_deleted_or_banned_person_is_404(world, change):
    setattr(world['other'], change, True)
    db.session.commit()
    for suffix in ('person', 'person/posts', 'person/comments'):
        assert _get(world, _path(world, suffix, world['other'], '&page=true'), world['statuses']).status_code == 404


def test_an_unknown_id_a_community_or_no_id_is_404(world):
    me = world['me'].user_name
    for query in ('?id=' + quote('https://nowhere.example/u/nobody', safe=''), f"?id={_id(world['community'])}",
                  '?id=', '', '?id=not%20a%20url'):
        assert _get(world, f'/u/{me}/person{query}', world['statuses']).status_code == 404


def test_a_person_hidden_here_is_404(world, monkeypatch):
    monkeypatch.setattr(c2s_reading, 'hidden_here', lambda person, signed_in: person.id == world['other'].id and signed_in)
    assert _read(world, world['other']).status_code == 404
    assert _read(world, world['me']).status_code == 200


# ------------------------------------------------------------------------------------------------------- P3, P4


def test_their_posts_newest_first_in_pages_rendered_as_the_other_reads(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    other = world['other']
    posts = [_post(world, other) for _ in range(3)]
    _post(world, other, deleted=True)
    _post(world, world['me'])   # someone else's
    collection = _get(world, _path(world, 'person/posts', other), world['statuses']).get_json()
    address = f"{world['me'].public_url()}/person/posts?id={_id(other)}"
    assert collection['type'] == 'OrderedCollection' and collection['id'] == address
    assert collection['first'] == f'{address}&page=true'
    first = _get(world, _path(world, 'person/posts', other, '&page=true'), world['statuses']).get_json()
    assert first['partOf'] == address and first['id'] == f'{address}&page=true' and 'next' in first
    items = _all(world, 'person/posts', other)
    assert [item['object']['id'] for item in items] == [post.ap_id for post in reversed(posts)]
    expected = create_activity_of(posts[2])
    expected['object']['comments'] = f"{world['me'].public_url()}/posts/{posts[2].id}/comments"
    expected['object']['attributedTo'] = reader_media.person_inline(other, BASE)
    expected['object'].update(c2s.reader_state(posts[2], world['me']))   # stage 22's V1, B3, S1
    assert items[0] == expected


def test_their_comments_newest_first_without_their_posts(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    other = world['other']
    post = _post(world, world['me'])
    _post(world, other)
    comments = [_comment(post, other) for _ in range(3)]
    _comment(post, other, deleted=True)
    _comment(post, world['me'])
    items = _all(world, 'person/comments', other)
    assert [item['object']['id'] for item in items] == [comment.ap_id for comment in reversed(comments)]
    assert all(item['type'] == 'Create' and item['object']['inReplyTo'] for item in items)


def test_their_profile_privacy_binds_the_owner_but_not_for_their_own(world):
    other, me = world['other'], world['me']
    post = _post(world, other)
    _comment(post, other)
    other.profile_community_posts = False   # the default: a profile shows neither to others
    other.profile_comments = False
    db.session.commit()
    assert not me.profile_community_posts and not me.profile_comments
    _comment(_post(world, me), me)
    assert _all(world, 'person/posts', other) == [] and _all(world, 'person/comments', other) == []
    assert len(_all(world, 'person/posts', me)) == 1 and len(_all(world, 'person/comments', me)) == 1


def test_a_post_the_owner_may_not_read_is_left_out(world):
    other = world['other']
    secret = make_community('profsecret')
    secret.private = True
    db.session.commit()
    post = make_post(secret, other, ap_id=f'{BASE}/post/prof-secret')
    db.session.commit()
    assert post.ap_id not in [item['object']['id'] for item in _all(world, 'person/posts', other)]


# ------------------------------------------------------------------------------------------------------------- P5


@pytest.mark.parametrize('suffix', ['person', 'person/posts', 'person/comments'])
def test_who_may_read(world, suffix):
    path = _path(world, suffix, world['other'], '&page=true')
    for token in (None, 'nonsense'):
        response = _get(world, path, token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Bearer error="invalid_token"'
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    apps, _refresh = tokens.issue_token(world['app'], None, 'read:statuses')
    for token in (theirs, apps):
        assert _get(world, path, token).status_code == 403
    response = _get(world, path, world['writes'])
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']
    response = _get(world, path, world['statuses'])
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Vary'].startswith('Accept, Authorization')
    browser = _get(world, path, world['statuses'], accept='text/html')
    assert browser.status_code == 302 and browser.headers['Location'].endswith(f"/u/{world['me'].user_name}")


def test_secure_mode_lets_the_owner_read_and_refuses_anyone_else_as_unsigned(world):
    for endpoint in ('user_person', 'user_person_posts', 'user_person_comments'):
        assert f'activitypub.{endpoint}' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    assert _read(world, world['other']).status_code == 200
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    for token in (theirs, None):
        response = _get(world, _path(world, 'person', world['other']), token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


# ------------------------------------------------------------------------------------------------------------- P6


def test_an_update_sets_the_name_and_about_text_federates_and_answers_the_person(world):
    response = _profile(world, name='  Pie Maker  ', source={'content': ' I bake *pies*. ', 'mediaType': 'text/markdown'})
    assert response.status_code == 201, response.get_data(as_text=True)
    answer = response.get_json()
    me = _fresh(world['me'])
    assert me.title == 'Pie Maker' and me.about == 'I bake *pies*.' and '<em>pies</em>' in me.about_html
    assert world['federated'] == [me.id]
    assert answer['type'] == 'Update' and answer['actor'] == me.public_url()
    assert answer['to'] == ['https://www.w3.org/ns/activitystreams#Public'] and answer['cc'] == [me.followers_url()]
    assert answer['object']['name'] == 'Pie Maker'
    assert answer['object']['source'] == {'content': 'I bake *pies*.', 'mediaType': 'text/markdown'}
    assert response.headers['Location'] == answer['id']
    assert _get(world, answer['id'].replace(BASE, '')).status_code == 200   # served from the activity log


def test_a_partial_update_changes_only_what_it_names(world):
    me = world['me']
    me.title, me.about, me.about_html = 'Old name', 'Old about', '<p>Old about</p>'
    db.session.commit()
    assert _profile(world, name='New name').status_code == 201
    assert (_fresh(me).title, _fresh(me).about) == ('New name', 'Old about')
    assert _profile(world, source={'content': 'New about', 'mediaType': 'text/markdown'}).status_code == 201
    assert (_fresh(me).title, _fresh(me).about) == ('New name', 'New about')
    assert _profile(world, image={'type': 'Image', 'url': 'https://elsewhere.example/a.png'}).status_code == 201
    assert (_fresh(me).title, _fresh(me).about, _fresh(me).cover_id) == ('New name', 'New about', None)
    # the picture: since stage 20 an upload of the owner's (spec 2026-12-23-c2s-media-upload-design U9)


def test_a_blank_name_or_about_clears_it(world):
    me = world['me']
    me.title, me.about, me.about_html = 'Old name', 'Old about', '<p>Old about</p>'
    db.session.commit()
    assert _profile(world, name='  ', source={'content': '', 'mediaType': 'text/markdown'}).status_code == 201
    me = _fresh(me)
    assert me.title is None and not me.about
    assert _read(world, me).get_json()['preferredUsername'] == 'profme'


def test_a_summary_is_read_as_html_when_no_markdown_source(world):
    assert _profile(world, summary='<p>Hello <b>you</b></p>', source={'content': 'x', 'mediaType': 'text/html'}) \
        .status_code == 201
    assert _fresh(world['me']).about == 'Hello you'


def test_the_limits(world):
    assert _profile(world, name='n' * 255, source={'content': 'a' * 1000, 'mediaType': 'text/markdown'}) \
        .status_code == 201
    _refused(_profile(world, name='n' * 256), 400, 'Validation failed: Display name is longer than 255 characters')
    _refused(_profile(world, source={'content': 'a' * 1001, 'mediaType': 'text/markdown'}), 400,
             'Validation failed: About text is longer than 1000 characters')
    _refused(_profile(world, summary='<p>' + 'a' * 1001 + '</p>'), 400,
             'Validation failed: About text is longer than 1000 characters')
    assert (_fresh(world['me']).title, len(_fresh(world['me']).about)) == ('n' * 255, 1000)


@pytest.mark.parametrize('fields, error', [
    ({'name': None}, 'Validation failed: Display name must be text'),
    ({'name': 5}, 'Validation failed: Display name must be text'),
    ({'summary': None}, 'Validation failed: About text must be text'),
    ({'source': None}, 'Validation failed: source must be an object'),
    ({'source': 'text'}, 'Validation failed: source must be an object'),
    ({'source': {'content': None, 'mediaType': 'text/markdown'}}, 'Validation failed: About text must be text'),
])
def test_a_null_or_wrong_value_is_refused_and_nothing_changes(world, fields, error):
    world['me'].title = 'Kept'
    db.session.commit()
    _refused(_profile(world, name='Changed', **fields) if 'name' not in fields else _profile(world, **fields), 400, error)
    assert _fresh(world['me']).title == 'Kept' and world['federated'] == []


def test_another_persons_profile_is_refused(world):
    body = {'type': 'Update', 'object': {'type': 'Person', 'id': world['other'].public_url(), 'name': 'Hacked'}}
    _refused(_send(world, body), 403, 'This action is not allowed')
    body['object']['id'] = None
    _refused(_send(world, body), 403, 'This action is not allowed')
    assert _fresh(world['other']).title is None


def test_a_profile_update_needs_write_accounts_and_write_statuses_is_not_enough(world):
    response = _profile(world, world['writes'], name='Nope')
    assert response.status_code == 403 and 'write:accounts' in response.headers['WWW-Authenticate']
    assert _fresh(world['me']).title is None
    response = _profile(world, world['accounts'], name='Yes')
    assert response.status_code == 201


def test_a_post_update_still_needs_write_statuses(world):
    body = {'type': 'Update', 'object': {'type': 'Note', 'id': f'{BASE}/post/nothing', 'content': 'x'}}
    response = _send(world, body, world['accounts'])
    assert response.status_code == 403 and 'write:statuses' in response.headers['WWW-Authenticate']


def test_a_silenced_owners_update_publishes_neither_their_about_text_nor_its_markdown(world):
    """The logged Update is served to anyone (it is public): it shows what the actor document shows, no more."""
    world['me'].ban_posts = True
    db.session.commit()
    answer = _profile(world, source={'content': 'Buy my *pills*', 'mediaType': 'text/markdown'}).get_json()
    assert 'source' not in answer['object'] and 'summary' not in answer['object']
    served = _get(world, answer['id'].replace(BASE, '')).get_data(as_text=True)
    assert 'pills' not in served
    assert _read(world, world['me']).get_json()['source']['content'] == 'Buy my *pills*'   # their own read keeps it
