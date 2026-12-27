"""Ruling R7's featured hashtags and featured accounts federated both ways (spec 2026-11-30-peertube-pixelfed-completion
§14.6, app.activitypub.featured_collections), shown on the web profile, managed from the web, and a person's followed
hashtags in their web home feed when they ask for it (User.home_followed_tags)."""
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from app import db
from app.activitypub import featured_collections
from app.activitypub.util import refresh_user_profile_task
from app.constants import VISIBILITY_FOLLOWERS, VISIBILITY_PUBLIC
from app.models import Endorsement, FeaturedTag, FollowedTag, Instance, Tag, User
from app.oauth_server import tokens
from app.shared import featured
from tests.factories import make_community, make_follow, make_post, make_user, seed_community_owner
from tests.schema_history import load_revision
from tests.test_user_settings import settings_payload
from tests.v193_helpers import csrf, logged_in

AP = {'Accept': 'application/activity+json'}
PEER = 'peer.example'


@pytest.fixture
def world(app, api_baseline):
    me = make_user(None, 'fedme', local=True, with_keys=True)
    friend = make_user(None, 'fedfriend', local=True, with_keys=True)
    friend.ap_profile_id = friend.public_url()   # as a local account has it
    pie, banned = Tag(name='pie', display_as='Pie'), Tag(name='nope', display_as='nope', banned=True)
    db.session.add_all([pie, banned])
    db.session.commit()
    return SimpleNamespace(me=me, friend=friend, pie=pie, banned=banned, client=app.test_client())


# outbound ------------------------------------------------------------------------------------------------------------

def test_the_actor_names_both_collections_with_their_terms(world):
    document = world.client.get(f'/u/{world.me.user_name}', headers=AP).get_json()
    assert document['featuredTags'] == f'{world.me.public_url()}/featured_tags'
    assert document['endorsements'] == f'{world.me.public_url()}/endorsements'
    terms = [term for term in document['@context'] if isinstance(term, dict) and 'endorsements' in term]
    assert terms and terms[0]['featuredTags'] == {'@id': 'toot:featuredTags', '@type': '@id'}


def test_the_featured_tags_collection_lists_the_unbanned_hashtags(world):
    featured.feature_tag(world.me.id, world.pie)
    db.session.add(FeaturedTag(user_id=world.me.id, tag_id=world.banned.id))
    db.session.commit()
    response = world.client.get(f'/u/{world.me.user_name}/featured_tags', headers=AP)
    assert response.status_code == 200 and response.content_type.startswith('application/activity+json')
    collection = response.get_json()
    assert collection['type'] == 'OrderedCollection' and collection['totalItems'] == 1
    (item,) = collection['orderedItems']
    assert item['type'] == 'Hashtag' and item['name'] == '#Pie' and item['href'].endswith('/tag/pie')


def test_the_endorsements_collection_lists_followed_featured_accounts_others_may_see(world):
    remote = make_user(_peer(), 'fedremote')
    gone = make_user(None, 'fedgone', local=True)
    for target in (world.friend, remote, gone):
        make_follow(world.me, target)
        featured.endorse(world.me, target)
    gone.banned = True
    db.session.commit()
    collection = world.client.get(f'/u/{world.me.user_name}/endorsements', headers=AP).get_json()
    assert collection['orderedItems'] == [world.friend.public_url(), remote.public_url()]
    assert collection['totalItems'] == 2


def test_the_collections_redirect_a_browser_and_refuse_nobody(world):
    for name in ('featured_tags', 'endorsements'):
        browser = world.client.get(f'/u/{world.me.user_name}/{name}')
        assert browser.status_code == 302 and browser.headers['Location'].endswith(f'/u/{world.me.user_name}')
        assert world.client.get(f'/u/nosuchperson/{name}', headers=AP).status_code == 404
    world.me.deleted = True
    db.session.commit()
    assert world.client.get(f'/u/{world.me.user_name}/endorsements', headers=AP).status_code == 410


# inbound -------------------------------------------------------------------------------------------------------------

def _peer():
    return Instance.query.filter_by(domain=PEER).first() or seed_community_owner(PEER)


def _remote(name='wakko'):
    user = make_user(_peer(), name)
    user.ap_public_url = user.ap_profile_id = f'https://{PEER}/u/{name}'
    db.session.commit()
    return user


def _document(name='wakko', **fields):
    return dict({'type': 'Person', 'id': f'https://{PEER}/u/{name}', 'preferredUsername': name,
                 'publicKey': {'publicKeyPem': '-----BEGIN PUBLIC KEY-----x'}}, **fields)


def _collection(items):
    return {'type': 'OrderedCollection', 'orderedItems': items}


def test_a_remote_actors_collections_are_read_on_refresh(app, world, http_mock):
    wakko = _remote()
    known = _remote('dot')
    http_mock.get(f'https://{PEER}/u/wakko').mock(return_value=httpx.Response(200, json=_document(
        featuredTags=f'https://{PEER}/u/wakko/tags', endorsements=f'https://{PEER}/u/wakko/endorsed')))
    http_mock.get(f'https://{PEER}/u/wakko/tags').mock(return_value=httpx.Response(200, json=_collection([
        {'type': 'Hashtag', 'name': '#PIE'}, {'type': 'Hashtag', 'name': '#unknown'},
        {'type': 'Hashtag', 'name': '#nope'}, {'type': 'Note', 'name': '#pie'}, 'pie'])))
    http_mock.get(f'https://{PEER}/u/wakko/endorsed').mock(return_value=httpx.Response(200, json=_collection([
        known.ap_profile_id, {'id': world.friend.public_url()}, 'https://elsewhere.example/u/never',
        wakko.ap_profile_id, 5, 'not a url'])))
    refresh_user_profile_task(wakko.id)
    assert [row.tag_id for row in featured.featured_tags_of(wakko.id)] == [world.pie.id]
    assert {row.target_id for row in Endorsement.query.filter_by(user_id=wakko.id)} == {known.id, world.friend.id}
    assert Tag.query.filter_by(name='unknown').first() is None   # nothing is made from a name


def test_the_mastodon_api_and_the_web_profile_show_a_remote_actors(app, world):
    wakko, dot = _remote(), _remote('dot')
    featured_collections.keep_featured_tags(wakko, [{'type': 'Hashtag', 'name': 'pie'}])
    featured_collections.keep_endorsements(wakko, [dot.ap_profile_id])
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], 'read', None)
    access, _refresh = tokens.issue_token(registered, world.me, 'read')
    headers = {'Authorization': f'Bearer {access}'}
    tags = world.client.get(f'/api/v1/accounts/{wakko.id}/featured_tags', headers=headers).get_json()
    assert [tag['name'] for tag in tags] == ['Pie']
    people = world.client.get(f'/api/v1/accounts/{wakko.id}/endorsements', headers=headers).get_json()
    assert [person['id'] for person in people] == [str(dot.id)]
    page = logged_in(app, world.me).get(f'/u/{wakko.ap_id}').get_data(as_text=True)
    assert 'id="featured_card"' in page and '/tag/pie' in page and dot.user_name in page


@pytest.mark.parametrize('url', ['https://elsewhere.example/u/wakko/tags', 'http://peer.example/u/wakko/tags',
                                 'https://peer.example:8443/u/wakko/tags', 'ftp://peer.example/tags', 5, None,
                                 'https://[broken/tags'])
def test_a_collection_off_the_actors_origin_is_never_fetched(app, world, url):
    wakko = _remote()
    featured.feature_tag(wakko.id, world.pie)
    featured_collections.read_remote_collections(wakko, _document(featuredTags=url))   # http_mock: any fetch raises
    assert len(featured.featured_tags_of(wakko.id)) == 1   # unreadable: kept as it was


def test_a_first_page_is_followed_once_on_the_same_origin_only(app, world, http_mock):
    wakko, dot = _remote(), _remote('dot')
    http_mock.get(f'https://{PEER}/tags').mock(return_value=httpx.Response(200, json={
        'type': 'OrderedCollection', 'first': f'https://{PEER}/tags/page1'}))
    http_mock.get(f'https://{PEER}/tags/page1').mock(return_value=httpx.Response(200, json={
        'orderedItems': [{'type': 'Hashtag', 'name': 'pie'}], 'next': f'https://{PEER}/tags?page=2'}))
    http_mock.get(f'https://{PEER}/endorsed').mock(return_value=httpx.Response(200, json={
        'type': 'Collection', 'first': {'items': [dot.ap_profile_id]}}))
    featured_collections.read_remote_collections(wakko, _document(featuredTags=f'https://{PEER}/tags',
                                                                  endorsements=f'https://{PEER}/endorsed'))
    assert [row.tag_id for row in featured.featured_tags_of(wakko.id)] == [world.pie.id]
    assert [row.target_id for row in Endorsement.query.filter_by(user_id=wakko.id)] == [dot.id]


@pytest.mark.parametrize('answer', [
    {'type': 'OrderedCollection', 'first': 'https://elsewhere.example/tags?page=1'},
    {'type': 'OrderedCollection', 'first': 5},
    {'type': 'OrderedCollection', 'orderedItems': 'pie'},
    {'type': 'OrderedCollection', 'first': {'orderedItems': {'name': 'pie'}}},
])
def test_a_collection_that_cannot_be_read_leaves_what_was_kept(app, world, http_mock, answer):
    wakko = _remote()
    featured.feature_tag(wakko.id, world.pie)
    http_mock.get(f'https://{PEER}/tags').mock(return_value=httpx.Response(200, json=answer))
    featured_collections.read_remote_collections(wakko, _document(featuredTags=f'https://{PEER}/tags'))
    assert len(featured.featured_tags_of(wakko.id)) == 1


@pytest.mark.parametrize('first_page', [httpx.Response(404), httpx.Response(200, json=['a list'])])
def test_a_first_page_that_cannot_be_read_leaves_what_was_kept(app, world, http_mock, first_page):
    wakko = _remote()
    featured.feature_tag(wakko.id, world.pie)
    http_mock.get(f'https://{PEER}/tags').mock(return_value=httpx.Response(200, json={'first': f'https://{PEER}/p1'}))
    http_mock.get(f'https://{PEER}/p1').mock(return_value=first_page)
    featured_collections.read_remote_collections(wakko, _document(featuredTags=f'https://{PEER}/tags'))
    assert len(featured.featured_tags_of(wakko.id)) == 1


def test_a_collection_no_longer_named_clears_and_a_failed_fetch_keeps(app, world, http_mock):
    wakko, dot = _remote(), _remote('dot')
    featured.feature_tag(wakko.id, world.pie)
    db.session.add(Endorsement(user_id=wakko.id, target_id=dot.id))
    db.session.commit()
    http_mock.get(f'https://{PEER}/endorsed').mock(return_value=httpx.Response(500))
    featured_collections.read_remote_collections(wakko, _document(endorsements=f'https://{PEER}/endorsed'))
    assert FeaturedTag.query.filter_by(user_id=wakko.id).count() == 0
    assert Endorsement.query.filter_by(user_id=wakko.id).count() == 1


def test_no_more_items_are_read_than_are_kept(app, world, monkeypatch):
    wakko = _remote()
    extra = Tag(name='cake', display_as='cake')
    db.session.add(extra)
    db.session.commit()
    monkeypatch.setattr(featured, 'MAX_FEATURED_TAGS', 1)
    monkeypatch.setattr(featured, 'MAX_ENDORSEMENTS', 1)
    with patch('app.activitypub.featured_collections.find_actor_by_url', return_value=world.friend) as finder:
        featured_collections.keep_endorsements(wakko, [f'https://{PEER}/u/{n}' for n in range(1000)])
    assert finder.call_count == 1
    featured_collections.keep_featured_tags(wakko, [{'type': 'Hashtag', 'name': 'cake'},
                                                     {'type': 'Hashtag', 'name': 'pie'}])
    assert [row.tag_id for row in featured.featured_tags_of(wakko.id)] == [extra.id]
    featured_collections.keep_featured_tags(wakko, [{'type': 'Hashtag', 'name': '#' + 'x' * 300}])
    assert featured.featured_tags_of(wakko.id) == []


def test_a_failure_is_logged_and_the_other_collection_still_read(app, world, http_mock):
    wakko, dot = _remote(), _remote('dot')
    http_mock.get(f'https://{PEER}/endorsed').mock(return_value=httpx.Response(200, json=_collection(
        [dot.ap_profile_id])))
    with patch.object(featured_collections, 'keep_featured_tags', side_effect=RuntimeError('boom')):
        featured_collections.read_remote_collections(wakko, _document(endorsements=f'https://{PEER}/endorsed'))
    assert [row.target_id for row in Endorsement.query.filter_by(user_id=wakko.id)] == [dot.id]


def test_a_local_actor_is_never_read(world):
    featured.feature_tag(world.me.id, world.pie)
    featured_collections.read_remote_collections(world.me, {})
    assert len(featured.featured_tags_of(world.me.id)) == 1


# the web -------------------------------------------------------------------------------------------------------------

def test_a_hashtag_is_followed_and_featured_from_its_page(app, world):
    client = logged_in(app, world.me)
    page = client.get('/tag/pie').get_data(as_text=True)
    assert '/tag/pie/follow' in page and '/tag/pie/feature' in page
    for action in ('follow', 'feature'):
        response = client.post(f'/tag/pie/{action}', data={'csrf_token': csrf(app, client)})
        assert response.status_code == 302 and response.headers['Location'].endswith('/tag/pie')
    assert FollowedTag.query.filter_by(user_id=world.me.id).count() == 1
    page = client.get('/tag/pie').get_data(as_text=True)
    assert '/tag/pie/unfollow' in page and '/tag/pie/unfeature' in page
    for action in ('unfollow', 'unfeature'):
        client.post(f'/tag/pie/{action}', data={'csrf_token': csrf(app, client)})
    assert (FollowedTag.query.count(), FeaturedTag.query.count()) == (0, 0)
    for name in ('nope', 'nosuchtag'):
        assert client.post(f'/tag/{name}/follow', data={'csrf_token': csrf(app, client)}).status_code == 404
    assert '/tag/nope/follow' not in client.get('/tag/nope').get_data(as_text=True)


def test_a_hashtag_over_the_limit_is_refused_with_a_message(app, world, monkeypatch):
    monkeypatch.setattr(featured, 'MAX_FEATURED_TAGS', 0)
    client = logged_in(app, world.me)
    client.post('/tag/pie/feature', data={'csrf_token': csrf(app, client)})
    assert FeaturedTag.query.count() == 0
    assert 'as many hashtags' in client.get('/tag/pie').get_data(as_text=True)


@pytest.mark.parametrize('action', ['follow', 'feature'])
def test_a_failure_that_is_not_the_limit_is_not_told_as_the_limit(app, world, monkeypatch, action):
    def broken(_user_id, _tag):
        raise RuntimeError('the database went away')

    monkeypatch.setattr(featured, f'{action}_tag', broken)
    client = logged_in(app, world.me)
    with pytest.raises(RuntimeError):
        client.post(f'/tag/pie/{action}', data={'csrf_token': csrf(app, client)})


def test_the_web_needs_a_login_to_follow_a_hashtag(app, world):
    assert world.client.post('/tag/pie/follow').status_code in (302, 401)
    assert FollowedTag.query.count() == 0


def test_an_account_followed_is_featured_from_its_profile_and_shown_there(app, world):
    make_follow(world.me, world.friend)
    client = logged_in(app, world.me)
    assert f'/user/{world.friend.id}/endorse' in client.get(f'/u/{world.friend.user_name}').get_data(as_text=True)
    response = client.post(f'/user/{world.friend.id}/endorse', data={'csrf_token': csrf(app, client)})
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/u/{world.friend.link()}')
    assert featured.endorsed(world.me.id, world.friend.id)
    assert f'/user/{world.friend.id}/unendorse' in client.get(f'/u/{world.friend.user_name}').get_data(as_text=True)
    mine = world.client.get(f'/u/{world.me.user_name}').get_data(as_text=True)   # anyone sees it
    assert 'id="featured_card"' in mine and world.friend.user_name in mine
    client.post(f'/user/{world.friend.id}/unendorse', data={'csrf_token': csrf(app, client)})
    assert not featured.endorsed(world.me.id, world.friend.id)
    assert 'id="featured_card"' not in world.client.get(f'/u/{world.me.user_name}').get_data(as_text=True)


@pytest.mark.parametrize('refusal, message', [('stranger', 'Follow them first'), ('self', 'cannot feature yourself'),
                                              ('full', 'as many accounts')])
def test_an_endorsement_refused_says_why(app, world, monkeypatch, refusal, message):
    target = world.me if refusal == 'self' else world.friend
    if refusal == 'full':
        make_follow(world.me, world.friend)
        monkeypatch.setattr(featured, 'MAX_ENDORSEMENTS', 0)
    client = logged_in(app, world.me)
    client.post(f'/user/{target.id}/endorse', data={'csrf_token': csrf(app, client)})
    assert Endorsement.query.count() == 0
    assert message in client.get('/').get_data(as_text=True) or \
        message in client.get(f'/u/{target.user_name}').get_data(as_text=True)


def test_an_endorsement_of_nobody_or_a_banned_account_is_404(app, world):
    client = logged_in(app, world.me)
    world.friend.banned = True
    db.session.commit()
    for user_id in (world.friend.id, 999999):
        assert client.post(f'/user/{user_id}/endorse', data={'csrf_token': csrf(app, client)}).status_code == 404


# the home feed setting -----------------------------------------------------------------------------------------------

def test_followed_hashtags_join_the_web_home_only_when_asked(app, world):
    community = make_community('fedelsewhere')
    post = make_post(community, world.friend, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}',
                     title='a tagged post far away')
    post.tags.append(world.pie)
    db.session.commit()
    featured.follow_tag(world.me.id, world.pie)
    client = logged_in(app, world.me)
    assert 'a tagged post far away' not in client.get('/home/subscribed').get_data(as_text=True)
    response = client.post('/user/settings', data=settings_payload(csrf(app, client), home_followed_tags='y'))
    assert response.status_code == 302
    assert db.session.get(User, world.me.id).home_followed_tags is True
    assert 'a tagged post far away' in client.get('/home/subscribed').get_data(as_text=True)
    world.pie.banned = True
    db.session.commit()
    assert 'a tagged post far away' not in client.get('/home/subscribed?result_id=x').get_data(as_text=True)


@pytest.mark.parametrize('visibility, listed', [(VISIBILITY_PUBLIC, True), (VISIBILITY_FOLLOWERS, False)])
def test_the_subscribed_rss_lists_only_public_followed_hashtag_posts(app, world, visibility, listed):
    community = make_community('fedrss')
    post = make_post(community, world.friend, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}',
                     title='TAGGEDRSSPOST')
    post.tags.append(world.pie)
    post.visibility = visibility
    if not listed:
        make_follow(world.me, world.friend)   # a follower may read the followers-only post, but no feed lists it
    world.me.rss_token, world.me.home_followed_tags = 'fed-rss-token', True
    db.session.commit()
    featured.follow_tag(world.me.id, world.pie)
    feed = app.test_client().get('/index/feed/subscribed', query_string={'token': 'fed-rss-token'})
    assert ('TAGGEDRSSPOST' in feed.get_data(as_text=True)) is listed


def test_the_migration_chains_and_reverses(app, api_baseline):
    migration = load_revision('*_home_followed_tags.py')
    assert migration.down_revision == 'd4b9e1f7a2c3'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert 'home_followed_tags' not in {c['name'] for c in inspect(connection).get_columns('user')}
            migration.upgrade()
            assert 'home_followed_tags' in {c['name'] for c in inspect(connection).get_columns('user')}
        connection.commit()
    person = make_user(None, 'fedmig', local=True)
    db.session.commit()
    assert db.session.get(User, person.id).home_followed_tags is False
