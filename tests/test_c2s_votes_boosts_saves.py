"""C2S stage 22 (spec docs/superpowers/specs/2026-12-24-c2s-votes-boosts-saves-design.md): where the owner may
downvote (V1), boosts through the outbox (B1-B3), and saves with their read (S1-S3)."""
import json
from itertools import count
from urllib.parse import quote

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.activitypub.person import person_document
from app.constants import DOWNVOTE_ACCEPT_NONE, POST_STATUS_REVIEWING
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.models import PostBookmark, PostBoost, PostReplyBookmark, Site, UserBlock
from app.oauth_server import tokens
from app.oauth_server.routes import SCOPE_LABELS
from app.shared import post as shared_post
from tests.factories import make_community, make_community_ban, make_post, make_post_reply, make_user

_SERIAL = count()
AS = 'application/activity+json'
CONTEXT = 'https://www.w3.org/ns/activitystreams'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):
        raise AssertionError('the C2S API fetched a URL')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.utils.get_request', no_fetch)
    boosts = []   # what would federate: (user, post, undo)
    monkeypatch.setattr('app.shared.tasks.boosts.queue_boost',
                        lambda user_id, post_id, undo=False: boosts.append((user_id, post_id, undo)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'c2s22me', local=True, with_keys=True)
    other = make_user(None, 'c2s22other', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    other.profile_community_posts = True   # their profile lists their posts (off by default), the read V1 is shown on
    cooking = make_community('cooking22')
    site = db.session.get(Site, 1)
    site.enable_downvotes = True
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'other': other, 'cooking': cooking, 'app': registered, 'token': access, 'boosts': boosts,
            'client': app.test_client()}


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps({'@context': CONTEXT, **body}),
                                headers={'Authorization': f"Bearer {token or world['token']}"}, content_type=AS)


def _get(world, path, token=None):
    headers = {'Accept': AS}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _created(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _post(world, community=None):
    return make_post(community or world['cooking'], world['other'],
                     ap_id=f'https://test.piefed.local/post/c2s22-{next(_SERIAL)}')


def _comment(post, author):
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/c2s22-{next(_SERIAL)}'
    db.session.commit()
    return reply


def _bookmarks(world) -> str:
    return f"{world['me'].public_url()}/bookmarks"


def _path(url: str) -> str:
    return url.replace('https://test.piefed.local', '')


def _saved_items(world, query='?page=true', token=None) -> dict:
    response = _get(world, _path(_bookmarks(world)) + query, token or world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _person_posts(world) -> list[dict]:
    """The other person's posts as the owner reads them (stage 19's person read): each item's object."""
    url = f"/u/{world['me'].user_name}/person/posts?id={quote(world['other'].public_url(), safe='')}&page=true"
    response = _get(world, url, world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    return [item['object'] for item in response.get_json()['orderedItems']]


def _state(item: dict, *terms) -> tuple:
    return tuple(item.get(term) for term in terms)


# ------------------------------------------------------------------------------------------------------------ V1


def test_each_item_says_whether_the_owner_may_downvote_it_and_did(world):
    post = _post(world)
    closed = make_community('nodownvotes22')
    closed.downvote_accept_mode = DOWNVOTE_ACCEPT_NONE
    db.session.commit()
    elsewhere = _post(world, closed)
    shown = {item['id']: item for item in _person_posts(world)}
    assert _state(shown[post.ap_id], 'downvotable', 'downvoted') == (True, False)
    assert _state(shown[elsewhere.ap_id], 'downvotable', 'downvoted') == (False, False)
    _created(_send(world, {'type': 'Dislike', 'object': post.ap_id}))
    assert _state({item['id']: item for item in _person_posts(world)}[post.ap_id], 'downvoted') == (True,)
    _refused(_send(world, {'type': 'Dislike', 'object': elsewhere.ap_id}), 403, 'This vote is not allowed here')


def test_a_community_that_bans_the_owner_is_not_downvotable_and_the_terms_are_defined(world):
    post = _post(world)
    make_community_ban(world['me'], world['cooking'])
    db.session.commit()
    assert _state({item['id']: item for item in _person_posts(world)}[post.ap_id], 'downvotable') == (False,)
    terms = person_document(world['me'])['@context'][-1]
    for term in ('downvotable', 'downvoted', 'boostable', 'boosted', 'saved'):
        assert terms[term] == {'@id': f'c2s:{term}', '@type': 'xsd:boolean'}
    assert terms['bookmarks'] == {'@id': 'c2s:bookmarks', '@type': '@id'}


# --------------------------------------------------------------------------------------------------------- B1-B3


def test_a_boost_goes_through_the_websites_own_and_is_shown_on_the_post(world):
    post = _post(world)
    item = {i['id']: i for i in _person_posts(world)}[post.ap_id]
    assert _state(item, 'boostable', 'boosted') == (True, False)
    activity = _created(_send(world, {'type': 'Announce', 'object': post.ap_id}))
    assert (activity['type'], activity['object']) == ('Announce', post.ap_id)
    assert PostBoost.query.filter_by(user_id=world['me'].id, post_id=post.id).count() == 1
    assert world['boosts'] == [(world['me'].id, post.id, False)]
    _created(_send(world, {'type': 'Announce', 'object': post.ap_id}))   # a second boost changes nothing
    assert PostBoost.query.filter_by(user_id=world['me'].id, post_id=post.id).count() == 1
    assert len(world['boosts']) == 1
    assert _state({i['id']: i for i in _person_posts(world)}[post.ap_id], 'boosted') == (True,)


def test_an_undo_takes_a_boost_back_by_embedded_activity_or_by_id(world):
    post = _post(world)
    boosted = _created(_send(world, {'type': 'Announce', 'object': post.ap_id}))
    _created(_send(world, {'type': 'Undo', 'object': boosted['id']}))
    assert PostBoost.query.filter_by(user_id=world['me'].id, post_id=post.id).count() == 0
    _created(_send(world, {'type': 'Announce', 'object': post.ap_id}))
    undone = _created(_send(world, {'type': 'Undo', 'object': {'type': 'Announce', 'object': post.ap_id}}))
    assert undone['object'] == {'type': 'Announce', 'actor': world['me'].public_url(), 'object': post.ap_id}
    assert PostBoost.query.filter_by(user_id=world['me'].id, post_id=post.id).count() == 0
    _created(_send(world, {'type': 'Undo', 'object': {'type': 'Announce', 'object': post.ap_id}}))   # nothing to undo
    assert [undo for _user, _post_id, undo in world['boosts']] == [False, True, False, True]


def test_comments_and_posts_the_website_would_not_boost_are_refused(world):
    post = _post(world)
    comment = _comment(post, world['other'])
    _refused(_send(world, {'type': 'Announce', 'object': comment.ap_id}), 422, 'Only posts can be boosted')
    assert 'boostable' not in {i['id']: i for i in _saved_after(world, comment)}[comment.ap_id]
    blocked = _post(world)
    db.session.add(UserBlock(blocker_id=world['other'].id, blocked_id=world['me'].id))   # its author blocks the owner
    db.session.commit()
    assert shared_post.may_boost(world['me'], blocked) is False
    assert _state({i['id']: i for i in _person_posts(world)}[blocked.ap_id], 'boostable') == (False,)
    _refused(_send(world, {'type': 'Announce', 'object': blocked.ap_id}), 403, 'This post cannot be boosted')
    _refused(_send(world, {'type': 'Announce', 'object': 'https://test.piefed.local/post/nowhere'}), 422,
             'unknown object')
    assert PostBoost.query.filter_by(user_id=world['me'].id).count() == 0 and world['boosts'] == []


def test_a_boost_needs_write_statuses(world):
    post = _post(world)
    token, _refresh = tokens.issue_token(world['app'], world['me'], 'read write:favourites')
    response = _send(world, {'type': 'Announce', 'object': post.ap_id}, token)
    assert response.status_code == 403 and 'write:statuses' in response.headers.get('WWW-Authenticate', '')


# --------------------------------------------------------------------------------------------------------- S1-S3


def test_add_and_remove_save_and_unsave_posts_and_comments_privately(world):
    post = _post(world)
    comment = _comment(post, world['other'])
    for row, model, column in ((post, PostBookmark, 'post_id'), (comment, PostReplyBookmark, 'post_reply_id')):
        saved = _created(_send(world, {'type': 'Add', 'object': row.ap_id, 'target': _bookmarks(world)}))
        assert (saved['type'], saved['object'], saved['target']) == ('Add', row.ap_id, _bookmarks(world))
        assert 'to' not in saved and 'cc' not in saved
        assert world['client'].get(_path(saved['id']), headers={'Accept': AS}).status_code == 404   # served to no one
        _created(_send(world, {'type': 'Add', 'object': row.ap_id, 'target': _bookmarks(world)}))   # once
        assert model.query.filter_by(user_id=world['me'].id, **{column: row.id}).count() == 1
        _created(_send(world, {'type': 'Remove', 'object': row.ap_id, 'target': _bookmarks(world)}))
        _created(_send(world, {'type': 'Remove', 'object': row.ap_id, 'target': _bookmarks(world)}))   # none left
        assert model.query.filter_by(user_id=world['me'].id, **{column: row.id}).count() == 0
    assert world['boosts'] == []


def test_a_save_needs_the_owners_bookmarks_as_target_and_write_bookmarks(world):
    post = _post(world)
    for target in (None, f"{world['other'].public_url()}/bookmarks", 'https://elsewhere.example/bookmarks'):
        body = {'type': 'Add', 'object': post.ap_id, **({'target': target} if target else {})}
        _refused(_send(world, body), 422, 'unsupported target')
    token, _refresh = tokens.issue_token(world['app'], world['me'], 'read write:statuses')
    response = _send(world, {'type': 'Add', 'object': post.ap_id, 'target': _bookmarks(world)}, token)
    assert response.status_code == 403 and 'write:bookmarks' in response.headers.get('WWW-Authenticate', '')
    assert PostBookmark.query.filter_by(user_id=world['me'].id).count() == 0


def _saved_after(world, *rows) -> list[dict]:
    for row in rows:
        _created(_send(world, {'type': 'Add', 'object': row.ap_id, 'target': _bookmarks(world)}))
    return [item['object'] for item in _saved_items(world)['orderedItems']]


def test_the_saves_read_lists_saved_posts_and_comments_newest_first_with_their_state(world):
    first, second = _post(world), _post(world)
    comment = _comment(first, world['other'])
    listed = _saved_after(world, first, comment, second)
    assert [item['id'] for item in listed] == [second.ap_id, comment.ap_id, first.ap_id]
    assert all(item['saved'] is True for item in listed)
    assert _state(listed[0], 'boostable', 'boosted', 'downvotable') == (True, False, True)
    actor = person_document(world['me'])
    assert actor['bookmarks'] == _bookmarks(world)
    collection = _get(world, _path(_bookmarks(world)), world['token'])
    assert collection.status_code == 200 and collection.headers['Cache-Control'] == 'private, no-store'
    assert collection.get_json()['first'] == f'{_bookmarks(world)}?page=true'


def test_the_saves_read_pages_and_leaves_out_deleted_items(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    posts = [_post(world) for _ in range(3)]
    gone = _post(world)
    on_gone = _comment(gone, world['other'])
    _saved_after(world, *posts, gone, on_gone)
    gone.deleted = True
    db.session.commit()
    page = _saved_items(world)
    assert [item['object']['id'] for item in page['orderedItems']] == [posts[2].ap_id, posts[1].ap_id]
    following = _saved_items(world, page['next'].split('/bookmarks')[1])
    assert [item['object']['id'] for item in following['orderedItems']] == [posts[0].ap_id]
    assert 'next' not in following and following['id'] == page['next']


def test_the_saves_read_leaves_out_what_the_owner_may_no_longer_open_and_pages_past_it(world, monkeypatch):
    monkeypatch.setattr('app.activitypub.routes.OUTBOX_PAGE_SIZE', 2)
    older, held, withheld = _post(world), _post(world), _post(world)
    on_held = _comment(held, world['other'])
    _saved_after(world, older, held, on_held, withheld)
    held.status = withheld.status = POST_STATUS_REVIEWING   # under review: only its author may open it
    db.session.commit()
    page = _saved_items(world)
    assert page['orderedItems'] == [] and 'next' in page, 'both saves of this page are withheld, and paging goes on'
    following = _saved_items(world, page['next'].split('/bookmarks')[1])
    assert [item['object']['id'] for item in following['orderedItems']] == [older.ap_id]
    assert 'next' not in following


def test_the_saves_read_is_the_owners_alone_and_needs_read_bookmarks(world):
    path = _path(_bookmarks(world)) + '?page=true'
    assert _get(world, path).status_code == 401
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read')
    assert _get(world, path, theirs).status_code == 403
    narrow, _refresh = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    response = _get(world, path, narrow)
    assert response.status_code == 403 and 'read:bookmarks' in response.headers.get('WWW-Authenticate', '')
    assert world['client'].get(path).status_code == 302   # a browser goes to the profile (D177)


def test_secure_modes_minimal_document_names_the_saves_and_the_owner_reads_them(world):
    assert 'bookmarks' in MINIMAL_ACTOR_FIELDS and 'activitypub.user_bookmarks' in BEARER_READ_ENDPOINTS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}", world['token']).get_json()
    assert document['bookmarks'] == _bookmarks(world)
    post = _post(world)
    assert [saved['id'] for saved in _saved_after(world, post)] == [post.ap_id]
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read')
    for token in (theirs, None):
        response = _get(world, _path(_bookmarks(world)) + '?page=true', token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


def test_the_consent_page_has_words_for_the_new_scopes(world):
    for scope in ('read:bookmarks', 'write:bookmarks', 'write:accounts', 'write:media'):
        assert SCOPE_LABELS[scope]
    assert 'boost' in str(SCOPE_LABELS['write:statuses'])

