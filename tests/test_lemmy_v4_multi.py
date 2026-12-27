"""Lemmy 1.0's multi-communities, which are PieFed's feeds: read, listed, made, edited, deleted, filled and followed
through the alpha API's feed handlers, with their rules.
"""
import pytest

from app import db
from app.models import Feed, FeedItem, FeedMember
from tests.factories import make_community, make_feed_item, make_feed_member, make_local_feed, make_user
from tests.lemmy_v4_client import bearer, call, refused

VIEW = 'MultiCommunityResponse'


@pytest.fixture
def feeds(lemmy_v4):
    """The shared world with someone else's public feed of one community, their private feed, and a community in
    neither.
    """
    owner = make_user(None, 'lemmyfourowner', local=True)
    community, other = make_community('lemmyfourfeedc'), make_community('lemmyfourfeedd')
    feed = make_local_feed('fourfeed', public=True, user=owner)
    feed.title, feed.description = 'Four feed', 'About four'
    make_feed_member(owner, feed, is_owner=True)
    make_feed_item(feed, community)
    private = make_local_feed('fourprivate', public=False, user=owner)
    make_feed_member(owner, private, is_owner=True)
    db.session.commit()
    return {**lemmy_v4, 'owner': owner, 'feed': feed, 'private': private, 'community': community, 'other': other,
            'as_owner': bearer(owner)}


def test_a_feed_is_a_multi_community(feeds):
    body = call(feeds, 'get', '/multi_community', {'id': feeds['feed'].id}, 'GetMultiCommunityResponse')
    multi = body['multi_community_view']['multi']
    assert (multi['name'], multi['title'], multi['sidebar'], multi['creator_id']) == \
        ('fourfeed', 'Four feed', 'About four', feeds['owner'].id)
    assert [view['community']['id'] for view in body['communities']] == [feeds['community'].id]
    assert call(feeds, 'get', '/multi_community', {'name': 'fourfeed'}, 'GetMultiCommunityResponse', headers={}) \
        ['multi_community_view']['multi']['id'] == feeds['feed'].id


def test_a_private_feed_is_its_owners_alone(feeds):
    assert refused(feeds, 'get', '/multi_community', {'id': feeds['private'].id}, status=404) == 'not_found'
    call(feeds, 'get', '/multi_community', {'id': feeds['private'].id}, 'GetMultiCommunityResponse',
         headers=feeds['as_owner'])
    assert refused(feeds, 'get', '/multi_community', {'id': 'x'}) == 'invalid_request'
    assert refused(feeds, 'get', '/multi_community', {}) == 'invalid_request'


def test_the_list_of_feeds(feeds):
    listed = call(feeds, 'get', '/multi_community/list', model='PagedResponse<MultiCommunityView>')
    assert [view['multi']['name'] for view in listed['items']] == ['fourfeed']
    assert call(feeds, 'get', '/multi_community/list', {'type_': 'local'}, 'PagedResponse<MultiCommunityView>') \
        == listed
    assert call(feeds, 'get', '/multi_community/list', {'type_': 'subscribed'},
                'PagedResponse<MultiCommunityView>') == {'items': []}
    assert call(feeds, 'get', '/multi_community/list', {'creator_id': feeds['person'].id},
                'PagedResponse<MultiCommunityView>') == {'items': []}
    assert call(feeds, 'get', '/multi_community/list', {'creator_id': feeds['owner'].id, 'search_term': 'FOUR'},
                'PagedResponse<MultiCommunityView>') == listed
    assert call(feeds, 'get', '/multi_community/list', {'search_term': 'nothing'},
                'PagedResponse<MultiCommunityView>') == {'items': []}
    assert refused(feeds, 'get', '/multi_community/list', {'type_': 'subscribed'}, headers={}) == 'not_logged_in'
    assert refused(feeds, 'get', '/multi_community/list', {'type_': 'mine'}) == 'invalid_request'


def test_a_feed_is_followed_and_left(feeds):
    body = call(feeds, 'post', '/multi_community/follow', {'multi_community_id': feeds['feed'].id, 'follow': True},
                VIEW)
    assert body['multi_community_view']['follow_state'] == 'accepted'
    make_feed_member(feeds['person'], feeds['private'])  # a private feed of someone else is never shown, even followed
    me = call(feeds, 'get', '/account', model='MyUserInfo')
    assert [view['multi']['id'] for view in me['multi_community_follows']] == [feeds['feed'].id]
    assert [view['multi']['name'] for view in call(feeds, 'get', '/multi_community/list', {'type_': 'subscribed'},
                                                   'PagedResponse<MultiCommunityView>')['items']] == ['fourfeed']
    body = call(feeds, 'post', '/multi_community/follow', {'multi_community_id': feeds['feed'].id, 'follow': False},
                VIEW)
    assert 'follow_state' not in body['multi_community_view']
    assert FeedMember.query.filter_by(feed_id=feeds['feed'].id, user_id=feeds['person'].id).count() == 0
    assert refused(feeds, 'post', '/multi_community/follow', {'multi_community_id': feeds['feed'].id}) == \
        'invalid_request'
    assert refused(feeds, 'post', '/multi_community/follow', {'multi_community_id': 'x', 'follow': True}) == \
        'invalid_request'


def test_a_feed_is_made_edited_and_deleted_by_its_owner(feeds):
    made = call(feeds, 'post', '/multi_community', {'name': 'fourmade', 'title': 'Made', 'sidebar': 'Side'}, VIEW)
    multi = made['multi_community_view']['multi']
    assert (multi['name'], multi['title'], multi['sidebar'], multi['creator_id']) == \
        ('fourmade', 'Made', 'Side', feeds['person'].id)
    edited = call(feeds, 'put', '/multi_community', {'id': multi['id'], 'title': 'Edited', 'summary': 'Short'}, VIEW)
    assert edited['multi_community_view']['multi']['title'] == 'Edited'
    assert edited['multi_community_view']['multi']['sidebar'] == 'Short'
    edited = call(feeds, 'put', '/multi_community', {'id': multi['id'], 'sidebar': 'Longer'}, VIEW)
    assert (edited['multi_community_view']['multi']['title'], edited['multi_community_view']['multi']['sidebar']) \
        == ('Edited', 'Longer')
    assert refused(feeds, 'put', '/multi_community', {'id': feeds['feed'].id, 'title': 'Mine now'},
                   status=401) == 'incorrect_login'
    deleted = call(feeds, 'put', '/multi_community', {'id': multi['id'], 'deleted': True}, VIEW)
    assert deleted['multi_community_view']['multi']['deleted'] is True
    assert db.session.get(Feed, multi['id']) is None
    assert refused(feeds, 'post', '/multi_community', {'title': 'No name'}) == 'invalid_request'
    assert refused(feeds, 'put', '/multi_community', {'id': True}) == 'invalid_request'


def test_communities_are_added_and_taken_out_by_the_owner(feeds):
    entry = {'id': feeds['feed'].id, 'community_id': feeds['other'].id}
    assert refused(feeds, 'post', '/multi_community/entry', entry, status=401) == 'incorrect_login'
    assert refused(feeds, 'post', '/multi_community/entry', {**entry, 'id': feeds['private'].id},
                   status=404) == 'not_found'
    body = call(feeds, 'post', '/multi_community/entry', entry, 'CommunityResponse', headers=feeds['as_owner'])
    assert body['community_view']['community']['id'] == feeds['other'].id
    call(feeds, 'post', '/multi_community/entry', entry, 'CommunityResponse', headers=feeds['as_owner'])
    assert FeedItem.query.filter_by(feed_id=feeds['feed'].id).count() == 2
    call(feeds, 'delete', '/multi_community/entry', entry, headers=feeds['as_owner'])
    assert [item.community_id for item in FeedItem.query.filter_by(feed_id=feeds['feed'].id)] == \
        [feeds['community'].id]
    assert refused(feeds, 'delete', '/multi_community/entry', entry, headers=feeds['as_owner'], status=404) == \
        'not_found'
    assert refused(feeds, 'post', '/multi_community/entry', {'id': feeds['feed'].id}, headers=feeds['as_owner']) \
        == 'invalid_request'
