"""Posts in Lemmy 1.0's API: a post, the feeds by cursor, making, editing, deleting, voting, saving, hiding and marking
read, a link's metadata, a post's notifications, a moderator's edit, and the person's own saved, liked, read and hidden
lists. Each answers in lemmy-js-client 1.0's type.
"""
import uuid
from unittest.mock import patch

import pytest

from app import db
from app.constants import POST_STATUS_SCHEDULED, VISIBILITY_FOLLOWERS
from app.models import CommunityMember, NotificationSubscription, Post, PostBookmark
from tests.factories import a_keypair, hide_post, make_community, make_community_flair, make_community_member, make_local_feed, \
    make_feed_item, make_post, make_post_reply, make_post_reply_bookmark, make_post_vote, make_user, mark_post_read
from tests.lemmy_v4_client import call, refused


@pytest.fixture
def world(lemmy_v4):
    """The shared world, whose person may post and has joined one of two communities, and someone else to post."""
    author = make_user(None, 'lemmyfourauthor', local=True)
    author.profile_community_posts = True  # or their posts would not be listed by creator
    lemmy_v4['person'].private_key, lemmy_v4['person'].public_key = a_keypair()  # a local account needs keys to post
    joined, other = make_community('lemmyfourjoined'), make_community('lemmyfourother')
    make_community_member(lemmy_v4['person'], joined)
    db.session.commit()
    return {**lemmy_v4, 'author': author, 'joined': joined, 'other': other}


def _post(world, community=None, title='A post', author=None):
    return make_post(community or world['joined'], author or world['author'],
                     ap_id=f'https://test.piefed.local/post/{uuid.uuid4().hex[:10]}', title=title)


def _titles(body) -> list[str]:
    return [view['post']['name'] for view in body['items']]


def _list(world, **query):
    return call(world, 'get', '/post/list', query, 'PagedResponse<PostView>')


def test_a_post_and_its_post_by_a_comment(world):
    post = _post(world, title='The post')
    reply = make_post_reply(post, world['author'])
    for query in ({'id': post.id}, {'comment_id': reply.id}):
        body = call(world, 'get', '/post', query, 'GetPostResponse')
        assert body['post_view']['post']['name'] == 'The post'
        assert body['community_view']['community_actions']['follow_state'] == 'accepted'
    assert refused(world, 'get', '/post', {'id': 999999}, status=404) == 'not_found'


def test_an_unpublished_post_is_read_and_acted_on_only_by_whom_its_page_shows_it_to(world):
    post = _post(world)
    post.status = POST_STATUS_SCHEDULED
    db.session.commit()
    assert refused(world, 'get', '/post', {'id': post.id}, status=404) == 'not_found'
    assert refused(world, 'put', '/post/save', {'post_id': post.id, 'save': True}, status=404) == 'not_found'
    call(world, 'get', '/post', {'id': post.id}, 'GetPostResponse', headers=_bearer(world['author']))


def _bearer(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


def test_the_feeds_page_by_cursor(world):
    for title in ('One', 'Two', 'Three'):
        _post(world, title=title)
    _post(world, world['other'], title='Elsewhere')
    first = _list(world, sort='new', community_id=world['joined'].id, limit=2)
    assert _titles(first) == ['Three', 'Two'] and first['next_page'] == '2' and 'prev_page' not in first
    rest = _list(world, sort='new', community_id=world['joined'].id, limit=2, page_cursor='2')
    assert _titles(rest) == ['One'] and rest['prev_page'] == '1' and 'next_page' not in rest
    assert _titles(_list(world, type_='subscribed', sort='new')) == ['Three', 'Two', 'One']
    assert _titles(_list(world, sort='new', community_name='lemmyfourother')) == ['Elsewhere']
    assert refused(world, 'get', '/post/list', {'type_': 'subscribed'}, headers={}, status=401) == 'incorrect_login'
    assert refused(world, 'get', '/post/list', {'sort': 'sideways'}) == 'invalid_request'


@pytest.mark.parametrize('sort', ['active', 'hot', 'new', 'old', 'top', 'scaled', 'most_comments', 'new_comments',
                                  'controversial'])
def test_each_of_lemmy_1_s_sorts_is_taken(world, sort):
    _post(world)
    assert len(_list(world, sort=sort, time_range_seconds='86400', community_id=world['joined'].id)['items']) == 1


def test_a_creator_a_search_term_nsfw_and_a_multi_community_narrow_the_feed(world):
    _post(world, title='By the author about cats'), _post(world, title='Dogs', author=world['person'])
    assert _titles(_list(world, creator_id=world['author'].id)) == ['By the author about cats']
    assert _titles(_list(world, creator_username='lemmyfour')) == ['Dogs']
    assert _titles(_list(world, search_term='cats', show_nsfw='true')) == ['By the author about cats']
    feed = make_local_feed('lemmyfourfeed', public=True)
    make_feed_item(feed, world['joined'])
    assert len(_list(world, multi_community_id=feed.id)['items']) == 2
    assert len(_list(world, multi_community_name='lemmyfourfeed')['items']) == 2
    assert refused(world, 'get', '/post/list', {'multi_community_id': 'x'}) == 'invalid_request'


def test_a_post_is_made_edited_and_deleted(world):
    body = call(world, 'post', '/post', {'name': 'Made here', 'community_id': world['joined'].id, 'body': 'Hi',
                                         'honeypot': None}, 'PostResponse')
    post_id = body['post_view']['post']['id']
    assert body['post_view']['post']['name'] == 'Made here'
    body = call(world, 'put', '/post', {'post_id': post_id, 'name': 'Edited', 'body': 'Changed'}, 'PostResponse')
    assert body['post_view']['post']['name'] == 'Edited' and body['post_view']['post']['body'] == 'Changed'
    body = call(world, 'delete', '/post', {'post_id': post_id, 'deleted': True}, 'PostResponse')
    assert body['post_view']['post']['deleted'] is True
    assert refused(world, 'post', '/post', {'name': 'Spam', 'community_id': world['joined'].id,
                                            'honeypot': 'filled'}) == 'honeypot_failed'


def test_a_vote_is_lemmy_1_s_is_upvote(world):
    post = _post(world)
    body = call(world, 'post', '/post/like', {'post_id': post.id, 'is_upvote': True}, 'PostResponse')
    assert body['post_view']['post_actions']['vote_is_upvote'] is True
    body = call(world, 'post', '/post/like', {'post_id': post.id, 'is_upvote': False}, 'PostResponse')
    assert body['post_view']['post_actions']['vote_is_upvote'] is False
    body = call(world, 'post', '/post/like', {'post_id': post.id}, 'PostResponse')
    assert 'post_actions' not in body['post_view'] or 'voted_at' not in body['post_view']['post_actions']
    assert refused(world, 'post', '/post/like', {'post_id': post.id, 'is_upvote': 'yes'}) == 'invalid_request'
    assert refused(world, 'post', '/post/like', {'post_id': 'x'}) == 'invalid_request'


def test_a_post_is_saved_hidden_and_read(world):
    post = _post(world)
    body = call(world, 'put', '/post/save', {'post_id': post.id, 'save': True}, 'PostResponse')
    assert body['post_view']['post_actions']['saved_at']
    body = call(world, 'post', '/post/hide', {'post_id': post.id, 'hide': True}, 'PostResponse')
    assert body['post_view']['post_actions']['hidden_at']
    call(world, 'post', '/post/hide', {'post_id': post.id, 'hide': False}, 'PostResponse')
    assert refused(world, 'post', '/post/hide', {'post_id': post.id}) == 'invalid_request'
    body = call(world, 'post', '/post/mark_as_read', {'post_id': post.id, 'read': True}, 'PostResponse')
    assert body['post_view']['post_actions']['read_at']
    assert refused(world, 'post', '/post/mark_as_read', {'read': True}) == 'invalid_request'


def test_several_posts_are_marked_read_at_most_fifty(world):
    posts = [_post(world, title=f'P{index}') for index in range(2)]
    assert call(world, 'post', '/post/mark_as_read/many', {'post_ids': [post.id for post in posts], 'read': True}) == \
        {'success': True}
    assert {view['post']['id'] for view in call(world, 'get', '/account/read', model='PagedResponse<PostView>')[
        'items']} == {post.id for post in posts}
    for ids in ([], list(range(1, 52))):
        assert refused(world, 'post', '/post/mark_as_read/many', {'post_ids': ids, 'read': True}) == 'invalid_request'


def test_a_links_metadata(world):
    with patch('app.lemmy.settings.get_site_metadata', return_value={'metadata': {'title': 'A page'}}):
        assert call(world, 'get', '/post/site_metadata', {'url': 'https://example.test/page'},
                    'GetSiteMetadataResponse') == {'metadata': {'title': 'A page'}}


def test_a_posts_notifications(world):
    post = _post(world)
    call(world, 'put', '/post/notifications', {'post_id': post.id, 'mode': 'all_comments'})
    assert NotificationSubscription.query.filter_by(user_id=world['person'].id, entity_id=post.id).count() == 1
    assert call(world, 'get', '/post', {'id': post.id}, 'GetPostResponse')['post_view']['post_actions'][
        'notifications'] == 'all_comments'
    call(world, 'put', '/post/notifications', {'post_id': post.id, 'mode': 'replies_and_mentions'})
    assert NotificationSubscription.query.filter_by(user_id=world['person'].id, entity_id=post.id).count() == 0
    call(world, 'put', '/post/notifications', {'post_id': post.id, 'mode': 'mute'})  # see test_thread_mute.py
    assert refused(world, 'put', '/post/notifications', {'post_id': post.id, 'mode': 'loud'}) == 'invalid_request'


def test_a_moderator_edits_a_posts_nsfw_mark_and_tags(world):
    post = _post(world)
    CommunityMember.query.filter_by(user_id=world['person'].id, community_id=world['joined'].id).one().is_moderator = \
        True
    db.session.commit()
    flair = make_community_flair(world['joined'], 'news', background_color='#0d6efd')
    body = call(world, 'put', '/post/mod_edit', {'post_id': post.id, 'nsfw': True, 'tags': [flair.id]},
                'PostResponse')
    assert body['post_view']['post']['nsfw'] is True
    assert [(tag['id'], tag['color']) for tag in body['post_view']['tags']] == [(flair.id, 'color07')]
    assert db.session.get(Post, post.id).nsfw is True
    assert call(world, 'put', '/post/mod_edit', {'post_id': post.id, 'tags': []}, 'PostResponse')['post_view'][
        'tags'] == []
    assert call(world, 'put', '/post/mod_edit', {'post_id': post.id, 'nsfw': False}, 'PostResponse')['post_view'][
        'post']['nsfw'] is False
    assert refused(world, 'put', '/post/mod_edit', {'post_id': post.id}) == 'invalid_request'
    stranger = make_user(None, 'lemmyfourstranger', local=True)
    assert refused(world, 'put', '/post/mod_edit', {'post_id': post.id, 'nsfw': False}, headers=_bearer(stranger),
                   status=401) == 'incorrect_login'


def test_the_saved_list_merges_posts_and_comments_newest_first(world):
    post = _post(world, title='Saved post')
    db.session.add(PostBookmark(post_id=post.id, user_id=world['person'].id))
    reply = make_post_reply(post, world['author'], body='Saved comment')
    make_post_reply_bookmark(world['person'], reply)
    body = call(world, 'get', '/account/saved', model='PagedResponse<PostCommentCombinedView>')
    assert [item['type_'] for item in body['items']] == ['comment', 'post']
    assert [item['type_'] for item in call(world, 'get', '/account/saved', {'type_': 'posts'},
                                           'PagedResponse<PostCommentCombinedView>')['items']] == ['post']
    assert [item['type_'] for item in call(world, 'get', '/account/saved', {'type_': 'comments'},
                                           'PagedResponse<PostCommentCombinedView>')['items']] == ['comment']
    assert refused(world, 'get', '/account/saved', {'type_': 'everything'}) == 'invalid_request'
    assert refused(world, 'get', '/account/saved', headers={}, status=401) == 'incorrect_login'


def test_the_liked_list_is_what_the_person_upvoted(world):
    post = _post(world, title='Liked')
    make_post_vote(world['person'], post, 1.0)
    for query in ({}, {'like_type': 'liked_only'}, {'like_type': 'all', 'type_': 'posts'}):
        body = call(world, 'get', '/account/liked', query, 'PagedResponse<PostCommentCombinedView>')
        assert [item['post']['name'] for item in body['items']] == ['Liked']
    assert refused(world, 'get', '/account/liked', {'like_type': 'disliked_only'}) == 'not_supported'
    assert refused(world, 'get', '/account/liked', {'like_type': 'loved'}) == 'invalid_request'


@pytest.mark.parametrize('path, mark', [('/account/read', mark_post_read), ('/account/hidden', hide_post)])
def test_the_read_and_hidden_lists_are_the_persons_own_that_they_may_still_read(world, path, mark):
    shown, gone = _post(world, title='Shown'), _post(world, title='Gone')
    private, third = _post(world, world['other'], title='Private'), _post(world, title='Third')
    for post in (shown, gone, private, third):
        mark(world['person'], post)
    gone.deleted = True
    world['other'].private = True
    db.session.commit()
    first = call(world, 'get', path, {'limit': 1}, 'PagedResponse<PostView>')
    assert _titles(first) == ['Third'] and first['next_page'] == '2'
    assert _titles(call(world, 'get', path, model='PagedResponse<PostView>')) == ['Third', 'Shown']


def test_a_followers_only_post_is_not_in_the_read_list_of_a_stranger(world):
    post = _post(world, title='Followers')
    mark_post_read(world['person'], post)
    post.visibility = VISIBILITY_FOLLOWERS
    db.session.commit()
    assert call(world, 'get', '/account/read', model='PagedResponse<PostView>') == {'items': []}
