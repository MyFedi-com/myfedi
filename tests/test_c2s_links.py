"""Two C2S reads about links: the owner's `proxyUrl`, which turns an address into the object it names, and a tag's
posts.
"""
import logging
from datetime import timedelta
from itertools import count
from types import SimpleNamespace
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.activitypub import c2s_proxy
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_ENDPOINT_NAMES, MINIMAL_ACTOR_FIELDS
from app.extensions import limiter
from app.models import BannedInstances, Tag
from app.oauth_server import tokens
from app.utils import utcnow
from tests.factories import make_community, make_community_member, make_instance, make_post, make_post_reply, \
    make_user

_SERIAL = count()
AS = 'application/activity+json'
PEER = 'peer26.example'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """A remote person, two local people, a community and a token for `me`. `fetched` records the addresses that would
    be fetched, and any real fetch fails the test.
    """
    fetched = []

    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)

    def no_resolve(url):
        fetched.append(url)
        return None
    monkeypatch.setattr(c2s_proxy, 'resolve_remote_post_from_search', no_resolve)
    monkeypatch.setattr(c2s_proxy, 'find_actor_or_create', lambda url: fetched.append(url))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2s26me', local=True, with_keys=True)
    other = make_user(None, 'c2s26other', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    peer = make_instance(PEER)
    alice = make_user(peer, 'alice26')
    group = make_community('linking26')
    db.session.commit()
    statuses, _refresh = tokens.issue_token(registered, me, 'read:statuses')
    return {'me': me, 'other': other, 'alice': alice, 'group': group, 'app': registered, 'token': statuses,
            'client': app.test_client(), 'fetched': fetched}


def _proxy(world, url=None, *, token=None, body=None, content_type='application/x-www-form-urlencoded'):
    """POST to the owner's proxy: `url` as its one id, or a `body` as given."""
    headers = {'Accept': AS, 'Content-Type': content_type}
    if token is not False:
        headers['Authorization'] = f"Bearer {token or world['token']}"
    data = body if body is not None else f'id={quote(url, safe="")}'
    return world['client'].post(f"/u/{world['me'].user_name}/proxy", data=data, headers=headers)


def _found(world, url) -> dict:
    response = _proxy(world, url)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.headers['Cache-Control'] == 'private, no-store'
    return response.get_json()


def _not_found(world, url):
    response = _proxy(world, url)
    assert (response.status_code, response.get_json()) == (404, {'error': 'not found'})


def _post(world, community=None, author=None, ap_id=None, **columns):
    number = next(_SERIAL)
    post = make_post(community or world['group'], author or world['other'],
                     ap_id or f'https://test.piefed.local/post/c2s26-{number}', title=f'item {number}')
    for column, value in columns.items():
        setattr(post, column, value)
    db.session.commit()
    return post


def test_the_actor_names_the_proxy_and_the_tag_read(world):
    document = world['client'].get(f"/u/{world['me'].user_name}", headers={'Accept': AS}).get_json()
    assert document['endpoints']['proxyUrl'] == f"{document['id']}/proxy"
    assert document['tagPosts'] == f"{document['id']}/tag"
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['tagPosts'] == {'@id': 'c2s:tagPosts', '@type': '@id'}
    assert terms['highlight'] == {'@id': 'c2s:highlight', '@type': '@id'}
    assert 'proxyUrl' in MINIMAL_ACTOR_ENDPOINT_NAMES and 'tagPosts' in MINIMAL_ACTOR_FIELDS
    assert 'activitypub.user_tag' in BEARER_READ_ENDPOINTS


def test_a_held_post_is_its_create_as_the_owners_reads_list_it(world):
    post = _post(world, author=world['alice'], ap_id=f'https://{PEER}/post/7')
    answer = _found(world, f'https://{PEER}/post/7')
    assert answer['type'] == 'Create' and answer['object']['id'] == f'https://{PEER}/post/7'
    assert answer['object']['comments'].endswith(f'/posts/{post.id}/comments')
    assert 'highlight' not in answer['object'] and world['fetched'] == []


def test_a_held_comment_is_its_posts_create_with_the_comment_highlighted(world):
    post = _post(world)
    reply = make_post_reply(post, world['alice'])
    reply.ap_id = f'https://{PEER}/comment/9'
    db.session.commit()
    answer = _found(world, f'https://{PEER}/comment/9')
    assert answer['object']['id'] == post.ap_id and answer['object']['highlight'] == f'https://{PEER}/comment/9'
    assert world['fetched'] == []


def test_a_held_person_is_the_owners_person_read(world):
    answer = _found(world, world['alice'].ap_profile_id)
    assert (answer['type'], answer['id'], answer['preferredUsername']) == ('Person', world['alice'].ap_profile_id,
                                                                           'alice26')
    assert answer['posts'].startswith(f"https://test.piefed.local/u/{world['me'].user_name}/person/posts?id=")
    assert world['fetched'] == []


def test_a_held_community_is_as_the_community_reads_list_it(world):
    remote = make_community('cats26', host=PEER)
    make_community_member(world['me'], remote)
    answer = _found(world, f'https://{PEER}/c/cats26')
    assert (answer['type'], answer['id'], answer['joined']) == ('Group', f'https://{PEER}/c/cats26', True)
    assert answer['posts'] == f"https://test.piefed.local/u/{world['me'].user_name}/communities/{remote.id}"


def test_one_of_this_servers_own_addresses_is_read_from_the_database_never_fetched(world):
    post = _post(world)
    answer = _found(world, f'https://test.piefed.local/post/{post.id}')
    assert answer['object']['comments'].endswith(f'/posts/{post.id}/comments')
    _not_found(world, 'https://test.piefed.local/post/999999')
    _not_found(world, 'https://test.piefed.local/u/nobody26')
    assert world['fetched'] == []


def test_an_address_not_held_is_fetched_as_a_post(world, monkeypatch):
    post = _post(world, author=world['alice'], ap_id=f'https://{PEER}/post/8')
    asked = []
    monkeypatch.setattr(c2s_proxy, 'find_liked_object', lambda url: None if not asked else post)
    monkeypatch.setattr(c2s_proxy, 'resolve_remote_post_from_search', lambda url: asked.append(url) or post)
    answer = _found(world, f'https://{PEER}/@alice26/8')
    assert answer['object']['id'] == f'https://{PEER}/post/8' and asked == [f'https://{PEER}/@alice26/8']


def test_a_fetched_comment_is_its_own_row_highlighted(world, monkeypatch):
    """The fetch answers with the comment's post, so the comment must be looked up again."""
    post = _post(world)
    reply = make_post_reply(post, world['alice'])
    reply.ap_id = f'https://{PEER}/comment/10'
    db.session.commit()
    asked = []
    monkeypatch.setattr(c2s_proxy, 'find_liked_object', lambda url: reply if asked else None)
    monkeypatch.setattr(c2s_proxy, 'resolve_remote_post_from_search', lambda url: asked.append(url) or post)
    answer = _found(world, f'https://{PEER}/comment/10')
    assert answer['object']['highlight'] == f'https://{PEER}/comment/10'


def test_an_address_that_is_not_a_post_is_fetched_as_an_actor(world, monkeypatch):
    bob = make_user(world['alice'].instance, 'bob26')
    monkeypatch.setattr(c2s_proxy, 'find_actor_or_create', lambda url: world['fetched'].append(url) or bob)
    answer = _found(world, f'https://{PEER}/@bob26')
    assert answer['id'] == bob.ap_profile_id
    assert world['fetched'] == [f'https://{PEER}/@bob26', f'https://{PEER}/@bob26']  # as a post, then as an actor


def test_an_address_that_names_nothing_anywhere_is_not_found(world):
    _not_found(world, f'https://{PEER}/nothing')
    assert world['fetched'] == [f'https://{PEER}/nothing', f'https://{PEER}/nothing']


def test_each_resolve_is_logged_without_the_address_or_token(world, caplog):
    """What a person looks up is private, and a token is a secret."""
    with caplog.at_level(logging.INFO):
        _not_found(world, f'https://{PEER}/secret-path')
        _found(world, world['alice'].ap_profile_id)
    lines = [record.getMessage() for record in caplog.records if 'c2s proxy' in record.getMessage()]
    assert lines == [f"c2s proxy: account {world['me'].id} not found", f"c2s proxy: account {world['me'].id} User"]
    assert not any('secret-path' in record.getMessage() or world['token'] in record.getMessage()
                   for record in caplog.records)


def test_what_the_owners_reads_would_not_show_is_not_found(world):
    """Saying more than "not found" would reveal that a hidden object is held here."""
    gone = _post(world, ap_id=f'https://{PEER}/post/11', deleted=True)
    assert gone.deleted
    _not_found(world, f'https://{PEER}/post/11')
    banned = make_user(world['alice'].instance, 'banned26')
    banned.banned = True
    deleted = make_user(world['alice'].instance, 'deleted26')
    deleted.deleted = True
    db.session.commit()
    _not_found(world, banned.ap_profile_id)
    _not_found(world, deleted.ap_profile_id)
    hidden = make_community('hidden26', host=PEER)
    hidden.private = True
    db.session.commit()
    _not_found(world, f'https://{PEER}/c/hidden26')
    in_hidden = _post(world, community=hidden, ap_id=f'https://{PEER}/post/12')
    assert in_hidden.community_id == hidden.id
    _not_found(world, f'https://{PEER}/post/12')
    assert world['fetched'] == []


def test_nothing_of_a_banned_server_is_answered_or_fetched(world):
    _post(world, author=world['alice'], ap_id=f'https://{PEER}/post/13')
    db.session.add(BannedInstances(domain=PEER))
    db.session.commit()
    _not_found(world, f'https://{PEER}/post/13')
    _not_found(world, world['alice'].ap_profile_id)
    _not_found(world, f'https://{PEER}/post/not-held')
    assert world['fetched'] == []


def test_a_feed_is_not_found(world, monkeypatch):
    monkeypatch.setattr(c2s_proxy, 'local_object_for_url', lambda url: SimpleNamespace())
    _not_found(world, 'https://test.piefed.local/f/somefeed')


@pytest.mark.parametrize('address', ['http://peer26.example/post/1', 'https://user:pw@peer26.example/post/1',
                                     'https://peer26.example:8443/post/1', 'https://peer26.example/post/1#c',
                                     'https:///post/1', 'not a url', 'https://[::1/post',
                                     'https://peer26.example/' + 'a' * 2048])
def test_an_address_not_taken_is_refused_unfetched(world, address):
    response = _proxy(world, address)
    assert (response.status_code, response.get_json()) == (400, {'error': 'Send one https id'})
    assert world['fetched'] == []


def test_port_443_and_the_longest_address_are_taken(world):
    _not_found(world, 'https://peer26.example:443/post/1')
    longest = 'https://peer26.example/' + 'a' * (2048 - len('https://peer26.example/'))
    _not_found(world, longest)


@pytest.mark.parametrize('body, content_type', [('', 'application/x-www-form-urlencoded'),
                                                ('id=https%3A%2F%2Fa.example%2F1&id=https%3A%2F%2Fb.example%2F2',
                                                 'application/x-www-form-urlencoded'),
                                                ('{"id": "https://a.example/1"}', 'application/json')])
def test_a_body_without_one_id_is_refused(world, body, content_type):
    response = _proxy(world, body=body, content_type=content_type)
    assert (response.status_code, response.get_json()) == (400, {'error': 'Send one https id'})


def test_the_proxy_is_its_owners_with_read_statuses(world):
    url = world['alice'].ap_profile_id
    assert _proxy(world, url, token=False).status_code == 401
    assert _proxy(world, url, token='not-a-token').status_code == 401  # noqa: S106 - a made-up token, to be refused
    stranger, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    response = _proxy(world, url, token=stranger)
    assert (response.status_code, response.get_json()) == (403, {'error': 'This is not your proxyUrl'})
    follows, _refresh = tokens.issue_token(world['app'], world['me'], 'read:follows')
    response = _proxy(world, url, token=follows)
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']
    response = world['client'].get(f"/u/{world['me'].user_name}/proxy",
                                   headers={'Accept': AS, 'Authorization': f"Bearer {world['token']}"})
    assert response.status_code == 405


def test_the_proxy_answers_the_limits_refusal_before_reading_the_body(world, monkeypatch):
    refusal = ({'error': 'Too many requests'}, 429)
    monkeypatch.setattr(c2s_proxy, 'limited', lambda owner: refusal)
    response = _proxy(world, body='')  # refused too, were it read first
    assert (response.status_code, response.get_json()) == (429, {'error': 'Too many requests'})
    assert world['fetched'] == []


@pytest.fixture
def limited_app(onion_guard_limits_limited_app):
    """An app context with the rate limiter on."""
    with onion_guard_limits_limited_app.app_context():
        limiter.reset()
        limiter.enabled = True
        try:
            yield onion_guard_limits_limited_app
        finally:
            limiter.reset()
            limiter.enabled = False


def test_an_account_may_make_30_requests_a_minute(limited_app):
    owner, someone = SimpleNamespace(id=26001), SimpleNamespace(id=26002)
    with limited_app.test_request_context('/u/me/proxy', method='POST'):
        assert [c2s_proxy.limited(owner) for _ in range(30)] == [None] * 30
        body, status = c2s_proxy.limited(owner)
        assert (status, body.get_json()) == (429, {'error': 'Too many requests'})
        assert 0 < int(body.headers['Retry-After']) <= 61  # the window's reset, rounded up
        assert c2s_proxy.limited(someone) is None  # each account has its own


def test_a_limit_with_no_reset_answers_429_without_retry_after(limited_app, monkeypatch):
    monkeypatch.setattr(c2s_proxy, '_retry_after', lambda error: None)
    owner = SimpleNamespace(id=26003)
    with limited_app.test_request_context('/u/me/proxy', method='POST'):
        for _ in range(30):
            c2s_proxy.limited(owner)
        body, status = c2s_proxy.limited(owner)
        assert status == 429 and 'Retry-After' not in body.headers


def _tag(world, query: str) -> str:
    return f"/u/{world['me'].user_name}/tag?{query}"


def _get(world, path, token=None):
    headers = {'Accept': AS}
    if token is not False:
        headers['Authorization'] = f"Bearer {token or world['token']}"
    return world['client'].get(path, headers=headers)


def _walk(world, path: str) -> list[str]:
    """The ids of every post in the collection at `path`, page after page."""
    response = _get(world, path)
    assert response.status_code == 200, response.get_data(as_text=True)
    url = response.get_json()['first']
    ids = []
    while url:
        page = _get(world, url.replace('https://test.piefed.local', '')).get_json()
        ids += [item['object']['id'] for item in page['orderedItems']]
        url = page.get('next')
    return ids


def _tagged(world, name, hours_ago, **columns):
    """A post with the tag `name`, posted `hours_ago`."""
    tag = Tag.query.filter_by(name=name).first() or Tag(name=name, display_as=name)
    post = _post(world, **columns)
    post.posted_at = utcnow() - timedelta(hours=hours_ago)
    post.tags.append(tag)
    db.session.commit()
    return post


def test_a_tags_posts_newest_first_by_its_name_in_any_case(world):
    old = _tagged(world, 'gardening', 5)
    new = _tagged(world, 'gardening', 1)
    _tagged(world, 'cooking', 2)
    collection = _get(world, _tag(world, 'name=Gardening')).get_json()
    assert collection['id'] == f"https://test.piefed.local/u/{world['me'].user_name}/tag?name=gardening"
    assert _walk(world, _tag(world, 'name=%23Gardening')) == [new.ap_id, old.ap_id]


def test_a_tags_posts_page_by_number(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    posts = [_tagged(world, 'paged', hours) for hours in (1, 2, 3)]
    first = _get(world, _tag(world, 'name=paged&page=1')).get_json()
    assert first['next'].endswith('name=paged&page=2') and len(first['orderedItems']) == 2
    assert _walk(world, _tag(world, 'name=paged')) == [post.ap_id for post in posts]


def test_a_tag_not_here_or_no_name_is_an_empty_collection(world):
    assert _walk(world, _tag(world, 'name=nosuchtag')) == []
    assert _walk(world, _tag(world, 'name=')) == []


def test_a_tags_posts_leave_out_what_the_owner_may_not_see(world):
    shown = _tagged(world, 'mixed', 1)
    _tagged(world, 'mixed', 2, deleted=True)
    hidden = make_community('privatetag26')
    hidden.private = True
    db.session.commit()
    _tagged(world, 'mixed', 3, community=hidden)
    assert _walk(world, _tag(world, 'name=mixed')) == [shown.ap_id]


def test_the_tag_read_is_its_owners_with_read_statuses(world):
    assert _get(world, _tag(world, 'name=x'), token=False).status_code == 401
    stranger, _refresh = tokens.issue_token(world['app'], world['other'], 'read:statuses')
    response = _get(world, _tag(world, 'name=x'), stranger)
    assert response.status_code == 403 and 'tag' in response.get_json()['error']
    follows, _refresh = tokens.issue_token(world['app'], world['me'], 'read:follows')
    response = _get(world, _tag(world, 'name=x'), follows)
    assert response.status_code == 403 and 'read:statuses' in response.headers['WWW-Authenticate']


def test_a_browser_goes_to_the_websites_tag_page(world):
    response = world['client'].get(_tag(world, 'name=Gardening'), headers={'Accept': 'text/html'})
    assert response.status_code == 302 and response.headers['Location'].endswith('/tag/gardening')
    assert world['client'].get(_tag(world, 'name='), headers={'Accept': 'text/html'}).status_code == 404

