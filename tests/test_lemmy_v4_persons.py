"""People, search, resolving an object and the known instances in Lemmy 1.0's API, each answered in lemmy-js-client
1.0's type. A PieFed feed is a multi-community here.
"""
import uuid

import pytest

from app import db
from app.models import AllowedInstances, BannedInstances, UserNote
from tests.factories import make_community, make_community_member, make_instance, make_local_feed, make_post, \
    make_post_reply, make_user
from tests.lemmy_v4_client import call, refused


@pytest.fixture
def world(lemmy_v4):
    """The shared world with something of each kind to find: a person who moderates a community, their post and
    comment, and one public and one private feed.
    """
    author, community = make_user(None, 'lemmyfourauthor', local=True), make_community('lemmyfourpeople')
    author.profile_community_posts = author.profile_comments = True  # their profile shows everything
    make_community_member(author, community, is_moderator=True)
    post = make_post(community, author, ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}',
                     title='Searchable fourpost')
    reply = make_post_reply(post, author, body='A searchable fourreply')
    reply.path, reply.depth, reply.ap_id = [0, reply.id], 0, f'https://test.piefed.local/comment/{reply.id}'
    feed = make_local_feed('lemmyfourpeoplefeed', public=True, user=author)
    make_local_feed('lemmyfourprivatefeed', public=False, user=author)
    db.session.commit()
    return {**lemmy_v4, 'author': author, 'community': community, 'post': post, 'reply': reply, 'feed': feed}


def test_a_person_by_id_or_name_with_what_they_moderate_and_their_feeds(world):
    for query in ({'person_id': world['author'].id}, {'username': 'lemmyfourauthor'}):
        body = call(world, 'get', '/person', query, 'GetPersonDetailsResponse')
        assert body['person_view']['person']['id'] == world['author'].id
        assert body['person_view']['person']['post_count'] == 1
        assert [row['community']['id'] for row in body['moderates']] == [world['community'].id]
        assert [row['multi']['id'] for row in body['multi_communities_created']] == [world['feed'].id]
    assert refused(world, 'get', '/person', {}) == 'no_id_given'
    assert refused(world, 'get', '/person', {'person_id': 'x'}) == 'invalid_request'
    assert refused(world, 'get', '/person', {'person_id': 999999}, status=404) == 'not_found'


@pytest.mark.parametrize('type_, kinds', [(None, ['comment', 'post']), ('posts', ['post']),
                                          ('comments', ['comment'])])
def test_a_persons_content(world, type_, kinds):
    query = {'person_id': world['author'].id, **({'type_': type_} if type_ else {})}
    body = call(world, 'get', '/person/content', query, 'PagedResponse<PostCommentCombinedView>')
    assert sorted(item['type_'] for item in body['items']) == kinds


def test_a_persons_content_in_one_community_and_by_page(world):
    other = make_community('lemmyfourelsewhere')
    make_post(other, world['author'], ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}')
    for query in ({'community_id': world['community'].id}, {'community_name': 'lemmyfourpeople'}):
        body = call(world, 'get', '/person/content', {'username': 'lemmyfourauthor', 'type_': 'posts', **query},
                    'PagedResponse<PostCommentCombinedView>')
        assert [item['post']['id'] for item in body['items']] == [world['post'].id]
    body = call(world, 'get', '/person/content', {'person_id': world['author'].id, 'type_': 'posts', 'limit': 1},
                'PagedResponse<PostCommentCombinedView>')
    assert len(body['items']) == 1 and body['next_page'] == '2'
    assert refused(world, 'get', '/person/content', {'person_id': world['author'].id, 'type_': 'votes'}) == \
        'invalid_request'
    assert refused(world, 'get', '/person/content', {'person_id': world['author'].id, 'community_id': 'x'}) == \
        'invalid_request'


@pytest.mark.parametrize('query', [{}, {'type_': 'local', 'sort': 'post_score'}, {'search_term': 'fourauth'},
                                   {'sort': 'old', 'limit': 50}])
def test_people_are_listed(world, query):
    body = call(world, 'get', '/person/list', query, 'PagedResponse<PersonView>')
    assert world['author'].id in [view['person']['id'] for view in body['items']]


def test_a_communitys_people_are_not_listed(world):
    assert refused(world, 'get', '/person/list', {'community_id': world['community'].id}) == 'not_supported'
    assert refused(world, 'get', '/person/list', {'sort': 'karma'}) == 'invalid_request'


def test_a_note_on_a_person_is_the_viewers_own(world):
    call(world, 'post', '/person/note', {'person_id': world['author'].id, 'note': 'Helpful'})
    assert UserNote.query.filter_by(user_id=world['person'].id, target_id=world['author'].id).one().body == 'Helpful'
    body = call(world, 'get', '/person', {'person_id': world['author'].id}, 'GetPersonDetailsResponse')
    assert body['person_view']['person_actions']['note'] == 'Helpful'
    call(world, 'post', '/person/note', {'person_id': world['author'].id, 'note': ''})
    assert UserNote.query.count() == 0
    assert refused(world, 'post', '/person/note', {'person_id': world['person'].id, 'note': 'Me'}) == \
        'cant_note_yourself'
    assert refused(world, 'post', '/person/note', {'person_id': world['author'].id, 'note': 'x' * 51}) == 'unknown'


def test_search_finds_each_kind(world):
    body = call(world, 'get', '/search', {'search_term': 'fourpeople'}, 'SearchResponse')
    assert [view['community']['id'] for view in body['communities']] == [world['community'].id]
    assert [row['multi']['id'] for row in body['multi_communities']] == [world['feed'].id]
    body = call(world, 'get', '/search', {'search_term': 'searchable', 'type_': 'posts', 'show_nsfw': 'true',
                                          'listing_type': 'all', 'creator_id': world['author'].id}, 'SearchResponse')
    assert [view['post']['id'] for view in body['posts']] == [world['post'].id] and body['comments'] == []
    body = call(world, 'get', '/search', {'search_term': 'searchable', 'type_': 'comments',
                                          'creator_username': 'lemmyfourauthor'}, 'SearchResponse')
    assert [view['comment']['id'] for view in body['comments']] == [world['reply'].id]
    body = call(world, 'get', '/search', {'search_term': 'fourauthor', 'type_': 'users'}, 'SearchResponse')
    assert [view['person']['id'] for view in body['persons']] == [world['author'].id]
    body = call(world, 'get', '/search', {'search_term': 'fourpeople', 'type_': 'multi_communities', 'limit': 1},
                'SearchResponse')
    assert [row['multi']['id'] for row in body['multi_communities']] == [world['feed'].id]


def test_search_by_url_and_by_page(world):
    world['post'].url = 'https://example.test/fourpage'
    db.session.commit()
    body = call(world, 'get', '/search', {'search_term': 'https://example.test/fourpage', 'type_': 'posts',
                                          'post_url_only': 'true'}, 'SearchResponse')
    assert [view['post']['id'] for view in body['posts']] == [world['post'].id]
    body = call(world, 'get', '/search', {'search_term': 'searchable', 'type_': 'posts', 'limit': 1,
                                          'page_cursor': '2'}, 'SearchResponse')
    assert body['prev_page'] == '1'


@pytest.mark.parametrize('query', [{}, {'search_term': ' '}, {'search_term': 'x', 'type_': 'everything'},
                                   {'search_term': 'x', 'creator_id': 'me'}])
def test_a_search_lemmy_would_refuse_is_refused(world, query):
    assert refused(world, 'get', '/search', query) == 'invalid_request'


def test_an_object_is_resolved_as_its_kind(world):
    for q, kind in ((world['post'].ap_id, 'post'), (world['reply'].ap_id, 'comment'),
                    (world['community'].ap_profile_id, 'community'), (world['author'].public_url(), 'person'),
                    (world['feed'].ap_profile_id, 'multi_community')):
        assert q and call(world, 'get', '/resolve_object', {'q': q}, 'ResolveObjectView')['type_'] == kind
    assert refused(world, 'get', '/resolve_object', {'q': 'https://test.piefed.local/nothing/here'}) == \
        'resolve_object_failed'
    assert refused(world, 'get', '/resolve_object', {'q': world['post'].ap_id}, headers={}, status=401) == \
        'incorrect_login'


def test_an_object_alpha_answers_with_nothing_lemmy_knows_is_not_found(world, monkeypatch):
    monkeypatch.setattr('app.lemmy.v4.persons.resolved_object', lambda: {})
    assert refused(world, 'get', '/resolve_object', {'q': 'x'}) == 'resolve_object_failed'


@pytest.mark.parametrize('kind, expected', [(None, {'linked.example', 'blocked.example', 'allowed.example'}),
                                            ('linked', {'linked.example', 'allowed.example'}),
                                            ('allowed', {'allowed.example'}), ('blocked', {'blocked.example'})])
def test_the_instances_known(world, kind, expected):
    for domain in ('linked.example', 'allowed.example', 'blocked.example'):
        make_instance(domain, software='lemmy')
    db.session.add(AllowedInstances(domain='allowed.example'))
    db.session.add(BannedInstances(domain='blocked.example'))
    db.session.commit()
    query = {'domain_filter': '.example', **({'kind': kind} if kind else {})}
    body = call(world, 'get', '/federated_instances', query, 'PagedResponse<FederatedInstanceView>')
    assert {item['instance']['domain'] for item in body['items']} == expected
    marked = {item['instance']['domain']: (bool(item.get('allowed')), bool(item.get('blocked')))
              for item in body['items']}
    assert marked.get('blocked.example', (False, True)) == (False, True)
    assert marked.get('allowed.example', (True, False)) == (True, False)


def test_a_kind_of_instance_lemmy_has_not_is_refused(world):
    assert refused(world, 'get', '/federated_instances', {'kind': 'friendly'}) == 'invalid_request'
    body = call(world, 'get', '/federated_instances', {'limit': 1, 'domain_filter': 'nothing.anywhere'},
                'PagedResponse<FederatedInstanceView>')
    assert body == {'items': []}
