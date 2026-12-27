"""Followed hashtags (their posts join the Mastodon home timeline), featured hashtags and featured accounts
(endorsements), kept in tables of their own (app.shared.featured) and served through Mastodon's endpoints. Their
federation, web pages and the web home's setting are in tests/test_featured_federation.py.
"""
import uuid
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect

from app import db
from app.constants import VISIBILITY_FOLLOWERS
from app.mastodon import ids
from app.models import Endorsement, FeaturedTag, FollowedTag, Tag, User, UserFollower
from app.oauth_server import tokens
from app.shared import featured
from tests.factories import make_community, make_follow, make_post, make_user
from tests.schema_history import load_revision

SCOPES = 'read write follow'


@pytest.fixture
def world(app, api_baseline):
    registered, _secret = tokens.register_app('Tusky', ['https://app.example/cb'], SCOPES, None)
    me, author, other = (make_user(None, name, local=True) for name in ('ftme', 'ftauthor', 'ftother'))
    community = make_community('ftphotos')
    community.show_all = True
    pie, cake, banned = Tag(name='pie', display_as='Pie'), Tag(name='cake', display_as='cake'), \
        Tag(name='banned', display_as='banned', banned=True)
    db.session.add_all([pie, cake, banned])
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, SCOPES)
    return SimpleNamespace(me=me, author=author, other=other, community=community, pie=pie, cake=cake, banned=banned,
                           app=registered, client=app.test_client(), headers={'Authorization': f'Bearer {access}'})


def _call(world, method, path, headers=None, **kwargs):
    return getattr(world.client, method)(path, headers=world.headers if headers is None else headers, **kwargs)


def _post(world, author, *tags, visibility=None):
    post = make_post(world.community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex}')
    post.tags.extend(tags)
    if visibility:
        post.visibility = visibility
    db.session.commit()
    return post


def test_a_tag_is_followed_and_unfollowed(world):
    followed = _call(world, 'post', '/api/v1/tags/Pie/follow')
    assert followed.status_code == 200 and followed.get_json()['following'] is True
    assert _call(world, 'post', '/api/v1/tags/pie/follow').get_json()['following'] is True
    assert FollowedTag.query.filter_by(user_id=world.me.id).count() == 1
    assert _call(world, 'get', '/api/v1/tags/pie').get_json()['following'] is True
    assert _call(world, 'post', '/api/v1/tags/pie/unfollow').get_json()['following'] is False
    assert FollowedTag.query.count() == 0
    for name in ('nosuchtag', 'banned'):
        assert _call(world, 'post', f'/api/v1/tags/{name}/follow').status_code == 404
    assert world.client.get('/api/v1/tags/pie').get_json()['following'] is False


def test_following_needs_its_scope_and_has_a_limit(world, monkeypatch):
    reader, _refresh = tokens.issue_token(world.app, world.me, 'read')
    assert _call(world, 'post', '/api/v1/tags/pie/follow', headers={'Authorization': f'Bearer {reader}'}) \
        .status_code == 403
    monkeypatch.setattr(featured, 'MAX_FOLLOWED_TAGS', 1)
    _call(world, 'post', '/api/v1/tags/pie/follow')
    refused = _call(world, 'post', '/api/v1/tags/cake/follow')
    assert refused.status_code == 422 and refused.get_json()['error'].startswith('Validation failed')


def test_followed_tags_are_listed_by_position(world):
    extra = [Tag(name=f'extra{index}', display_as=f'extra{index}') for index in range(3)]
    db.session.add_all(extra)
    db.session.commit()
    for tag in [world.pie, world.cake, *extra]:
        featured.follow_tag(world.me.id, tag)
    first = _call(world, 'get', '/api/v1/followed_tags?limit=2')
    names = [tag['name'] for tag in first.get_json()]
    assert len(names) == 2 and 'max_id=' in first.headers['Link']
    max_id = first.headers['Link'].split('max_id=')[1].split('&')[0]
    second = _call(world, 'get', f'/api/v1/followed_tags?limit=2&max_id={max_id}').get_json()
    assert not set(names) & {tag['name'] for tag in second}
    everything = _call(world, 'get', '/api/v1/followed_tags?limit=99999').get_json()
    assert len(everything) == 5 and all(tag['following'] for tag in everything)
    assert 'rel="next"' not in _call(world, 'get', '/api/v1/followed_tags').headers.get('Link', '')
    world.pie.banned = True
    db.session.commit()
    assert 'Pie' not in [tag['name'] for tag in _call(world, 'get', '/api/v1/followed_tags').get_json()]


def test_a_followed_tags_posts_join_the_home_timeline_once(world):
    strangers = _post(world, world.author, world.pie)
    untagged = _post(world, world.author)
    friend_tagged = _post(world, world.other, world.pie)
    make_follow(world.me, world.other)
    db.session.commit()

    def home():
        return [status['id'] for status in _call(world, 'get', '/api/v1/timelines/home').get_json()]

    assert ids.status_id(strangers) not in home()
    featured.follow_tag(world.me.id, world.pie)
    timeline = home()
    assert ids.status_id(strangers) in timeline and ids.status_id(untagged) not in timeline
    assert timeline.count(ids.status_id(friend_tagged)) == 1
    hidden = _post(world, world.author, world.pie, visibility=VISIBILITY_FOLLOWERS)
    assert ids.status_id(hidden) not in home()
    featured.unfollow_tag(world.me.id, world.pie)
    assert ids.status_id(strangers) not in home()


def test_a_tag_is_featured_and_counted_as_anyone_may_list(world):
    world.me.profile_community_posts = True   # so that community posts count
    db.session.commit()
    _post(world, world.me, world.pie)
    _post(world, world.me, world.pie, visibility=VISIBILITY_FOLLOWERS)   # not public, so not counted
    created = _call(world, 'post', '/api/v1/featured_tags', json={'name': '#Pie'})
    assert created.status_code == 200, created.get_data(as_text=True)
    body = created.get_json()
    assert body['name'] == 'Pie' and body['statuses_count'] == 1 and body['last_status_at'] and body['url'].endswith(
        '/tag/pie')
    assert _call(world, 'post', '/api/v1/featured_tags', data={'name': 'pie'}).get_json()['id'] == body['id']
    assert [row['id'] for row in _call(world, 'get', '/api/v1/featured_tags').get_json()] == [body['id']]
    other = _call(world, 'get', f'/api/v1/accounts/{world.me.id}/featured_tags', headers={}).get_json()
    assert [row['name'] for row in other] == ['Pie']
    assert _call(world, 'get', '/api/v1/tags/pie').get_json()['featuring'] is True
    assert _call(world, 'delete', f"/api/v1/featured_tags/{body['id']}").get_json() == {}
    assert FeaturedTag.query.count() == 0


def test_a_profile_that_shows_no_community_posts_counts_its_microblog_alone(world):
    world.me.profile_community_posts = False
    db.session.commit()
    _post(world, world.me, world.cake)   # which the profile does not show
    row = featured.feature_tag(world.me.id, world.cake)
    with world.client.application.test_request_context():
        assert featured.tag_use(world.me, row.tag_id)[0] == 0


@pytest.mark.parametrize('body', [{}, {'name': ''}, {'name': 'nosuchtag'}, {'name': 'banned'}, {'name': 7}])
def test_featuring_names_a_known_tag(world, body):
    assert _call(world, 'post', '/api/v1/featured_tags', json=body).status_code == 422


def test_featuring_has_a_limit_and_another_persons_row_is_nobodys(world, monkeypatch):
    monkeypatch.setattr(featured, 'MAX_FEATURED_TAGS', 1)
    _call(world, 'post', '/api/v1/tags/pie/feature')
    assert _call(world, 'post', '/api/v1/featured_tags', json={'name': 'cake'}).status_code == 422
    assert _call(world, 'post', '/api/v1/tags/cake/feature').status_code == 422
    theirs = featured.feature_tag(world.other.id, world.cake)
    for featured_id in (str(theirs.id), 'abc', '99999999999'):
        assert _call(world, 'delete', f'/api/v1/featured_tags/{featured_id}').status_code == 404
    assert _call(world, 'post', '/api/v1/tags/pie/unfeature').get_json()['featuring'] is False


def test_suggestions_are_the_persons_most_used_tags_not_featured(world):
    for _ in range(2):
        _post(world, world.me, world.cake)
    _post(world, world.me, world.pie)
    _post(world, world.me, world.banned)
    assert [tag['name'] for tag in _call(world, 'get', '/api/v1/featured_tags/suggestions').get_json()] == \
        ['cake', 'Pie']
    featured.feature_tag(world.me.id, world.cake)
    assert [tag['name'] for tag in _call(world, 'get', '/api/v1/featured_tags/suggestions').get_json()] == ['Pie']


def test_an_account_nobody_holds_has_no_featured_anything(world):
    for path in ('featured_tags', 'endorsements', 'identity_proofs'):
        assert _call(world, 'get', f'/api/v1/accounts/99999999/{path}').status_code == 404
    assert _call(world, 'get', f'/api/v1/accounts/{world.other.id}/identity_proofs').get_json() == []


@pytest.mark.parametrize('action', ['endorse', 'pin'])
def test_an_account_followed_is_endorsed_and_listed(world, action):
    refused = _call(world, 'post', f'/api/v1/accounts/{world.other.id}/{action}')
    assert refused.status_code == 422 and 'following' in refused.get_json()['error']
    make_follow(world.me, world.other)
    db.session.commit()
    relation = _call(world, 'post', f'/api/v1/accounts/{world.other.id}/{action}').get_json()
    assert relation['endorsed'] is True and relation['following'] is True
    assert [person['id'] for person in _call(world, 'get', '/api/v1/endorsements').get_json()] == [str(world.other.id)]
    public = _call(world, 'get', f'/api/v1/accounts/{world.me.id}/endorsements', headers={}).get_json()
    assert [person['id'] for person in public] == [str(world.other.id)]
    unaction = 'unendorse' if action == 'endorse' else 'unpin'
    assert _call(world, 'post', f'/api/v1/accounts/{world.other.id}/{unaction}').get_json()['endorsed'] is False
    assert Endorsement.query.count() == 0


def test_an_endorsement_ends_with_the_follow(world):
    make_follow(world.me, world.other)
    db.session.commit()
    featured.endorse(world.me, world.other)
    featured.endorse(world.me, world.other)
    UserFollower.query.filter_by(local_user_id=world.me.id, remote_user_id=world.other.id).delete()
    db.session.commit()
    assert _call(world, 'get', '/api/v1/endorsements').get_json() == []
    relation = _call(world, 'get', f'/api/v1/accounts/relationships?id={world.other.id}').get_json()[0]
    assert relation['endorsed'] is False


def test_endorsing_oneself_or_too_many_is_refused(world, monkeypatch):
    assert 'yourself' in _call(world, 'post', f'/api/v1/accounts/{world.me.id}/endorse').get_json()['error']
    monkeypatch.setattr(featured, 'MAX_ENDORSEMENTS', 1)
    for person in (world.other, world.author):
        make_follow(world.me, person)
    db.session.commit()
    _call(world, 'post', f'/api/v1/accounts/{world.other.id}/endorse')
    assert _call(world, 'post', f'/api/v1/accounts/{world.author.id}/endorse').status_code == 422
    for action in ('endorse', 'unendorse'):
        assert _call(world, 'post', f'/api/v1/accounts/99999999/{action}').status_code == 404


def test_endorsements_page_by_account_id(world):
    people = [make_user(None, f'ftpage{index}', local=True) for index in range(3)]
    for person in people:
        make_follow(world.me, person)
    db.session.commit()
    for person in people:
        featured.endorse(world.me, person)
    first = _call(world, 'get', '/api/v1/endorsements?limit=2')
    assert len(first.get_json()) == 2 and 'max_id=' in first.headers['Link']
    rest = _call(world, 'get', f"/api/v1/endorsements?limit=2&max_id={first.get_json()[-1]['id']}").get_json()
    assert [person['id'] for person in rest] == [str(people[0].id)]


def test_the_instance_advertises_the_featured_tags_limit(world):
    assert world.client.get('/api/v1/instance').get_json()['configuration']['accounts']['max_featured_tags'] == 10


def test_the_migration_chains_and_reverses(app, api_baseline):
    migration = load_revision('*_tags_followed_featured_and_endorsements.py')
    assert migration.down_revision == 'bdd8ca197bc6'
    with db.engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert not {'followed_tag', 'featured_tag', 'endorsement'} & set(inspect(connection).get_table_names())
            migration.upgrade()
            assert {'followed_tag', 'featured_tag', 'endorsement'} <= set(inspect(connection).get_table_names())
        connection.commit()
    person, target = make_user(None, 'ftmig', local=True), make_user(None, 'ftmigtarget', local=True)
    tag = Tag(name='migrated', display_as='migrated')
    db.session.add(tag)
    db.session.commit()
    featured.follow_tag(person.id, tag)
    featured.feature_tag(person.id, tag)
    db.session.add(Endorsement(user_id=person.id, target_id=target.id))
    db.session.commit()
    db.session.delete(db.session.get(User, target.id))   # a deleted person takes their rows along
    db.session.delete(db.session.get(Tag, tag.id))
    db.session.commit()
    assert (FollowedTag.query.count(), FeaturedTag.query.count(), Endorsement.query.count()) == (0, 0, 0)
