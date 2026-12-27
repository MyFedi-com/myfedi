"""The endpoints that serve content to peers: a post, its replies and context, a comment, and a logged activity
with its result.

Covers what a peer gets (JSON, a redirect to the origin, a refusal or a Tombstone), what a browser gets, and
the caching headers. The serialisers and HTML views the routes call are doubled by `_double_the_delegates`.
"""
from unittest.mock import patch

import pytest

from app import db
from app.activitypub import routes as activitypub_routes
from app.activitypub import util as activitypub_util
from app.activitypub.signature import HttpSignature
from app.constants import POST_STATUS_PUBLISHED, POST_STATUS_REVIEWING
from app.models import Instance
from tests.factories import (make_activitypub_log, make_community, make_instance,
                             make_instance_block, make_post, make_post_reply, make_user)
from tests.test_actor_profiles import seed_actors

AP_ACCEPT = 'application/activity+json'


def ap_get(app, path, user_agent=None):
    """GET an endpoint as an unsigned ActivityPub client.

    `user_agent` is the agent string a peer volunteers; requestor_domain() reads a domain from it only when
    it contains a '+'. See `signed_ap_get` for a signed request.
    """
    headers = {'Accept': AP_ACCEPT}
    if user_agent is not None:
        headers['User-Agent'] = user_agent
    with app.test_client() as client:
        return client.get(path, headers=headers)


def browser_get(app, path):
    """GET with no Accept header: a post or comment answers with its HTML page, the collections with a 400."""
    with app.test_client() as client:
        return client.get(path)


def seed_local_post(community=None, user=None, title='a post'):
    """A local post in a local community, by a local author. Returns (community, user, post). `ap_id=None` makes
    it local, so the routes serve it instead of redirecting.
    """
    site, instance = seed_actors()
    community = community or make_community(name='books', host='test.piefed.local')
    user = user or make_user(instance, 'poster', local=True)
    post = make_post(community, user, None, title=title)
    db.session.commit()
    return community, user, post


def _double_the_delegates(monkeypatch):
    """Replace the functions the routes call with doubles, and return a dict of what each was passed.

    Each is patched on the module that looks it up: `activitypub_routes`, or `post_routes` for the HTML
    views.
    """
    calls = {}
    for name, result in (('post_to_page', {'type': 'Page', 'id': 'https://test.piefed.local/post/1'}),
                         ('comment_model_to_json', {'type': 'Note', 'id': 'https://test.piefed.local/comment/1'}),
                         ('post_replies_for_ap', [{'type': 'Note', 'id': 'https://test.piefed.local/comment/1'}])):
        calls[name] = []
        monkeypatch.setattr(activitypub_routes, name,
                            lambda obj, _n=name, _r=result: calls[_n].append(obj) or dict(_r) if isinstance(_r, dict) else calls[_n].append(obj) or list(_r))
    for name in ('continue_discussion', 'show_post'):
        calls[name] = []
        monkeypatch.setattr(activitypub_routes.post_routes, name,
                            lambda *a, _n=name, **kw: calls[_n].append((a, kw)) or f'HTML:{_n}')
    calls['block_honey_pot'] = []
    monkeypatch.setattr(activitypub_routes, 'block_honey_pot',
                        lambda: calls['block_honey_pot'].append(True))
    return calls


def test_a_comment_is_served_as_activitypub_json(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=120'
    assert response.json['type'] == 'Note'
    assert calls['comment_model_to_json'] == [reply]


def test_a_comment_response_sets_its_link_and_vary_headers(app, db_session, monkeypatch):
    """Flask-Compress adds Accept-Encoding to the route's Vary."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 200
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'
    assert response.headers['Link'] == \
        f'<https://test.piefed.local/comment/{reply.id}>; rel="alternate"; type="text/html"'


def test_an_unknown_comment_is_404(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    seed_actors()

    response = ap_get(app, '/comment/999999')

    assert response.status_code == 404


def test_a_comment_in_a_local_only_community_is_403(app, db_session, monkeypatch):
    """`private` is set to False, so only `local_only` can cause the refusal."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = True
    community.private = False
    db.session.commit()
    reply = make_post_reply(post, author)

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 403


def test_a_comment_in_a_private_community_is_403(app, db_session, monkeypatch):
    """`local_only` is set to False, so only `private` can cause the refusal."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = False
    community.private = True
    db.session.commit()
    reply = make_post_reply(post, author)

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 403


def test_a_remote_comment_redirects_to_its_origin(app, db_session, monkeypatch):
    """The origin stays authoritative for its own comment."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://peer.example/comment/9'
    db.session.commit()

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 301
    assert response.headers['Location'] == 'https://peer.example/comment/9'
    assert calls['comment_model_to_json'] == []


def test_a_deleted_comment_is_410_with_a_tombstone(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)
    reply.ap_id = f'https://test.piefed.local/comment/{reply.id}'
    reply.deleted = True
    db.session.commit()

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 410
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.json['type'] == 'Tombstone'
    assert response.json['formerType'] == 'Note'
    assert response.json['id'] == reply.ap_id
    assert calls['comment_model_to_json'] == []


def test_a_deleted_comment_in_a_private_community_is_403_not_410(app, db_session, monkeypatch):
    """A Tombstone must not confirm that a comment existed where the caller may not see."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.private = True
    db.session.commit()
    reply = make_post_reply(post, author)
    reply.deleted = True
    db.session.commit()

    response = ap_get(app, f'/comment/{reply.id}')

    assert response.status_code == 403


def test_a_comment_is_served_to_an_instance_the_author_has_blocked(app, db_session, monkeypatch):
    """A comment is public, and an unsigned request or another User-Agent would get round a refusal. Varying on
    the requester would also keep it out of shared caches.
    """
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    make_instance_block(author, make_instance('blocked.example'))
    reply = make_post_reply(post, author)

    response = ap_get(app, f'/comment/{reply.id}', user_agent='Test (+https://blocked.example)')

    assert response.status_code == 200
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def test_a_browser_request_for_a_comment_delegates_to_the_discussion_view(app, db_session, monkeypatch):
    """continue_discussion takes the post's id and then the comment's; swapping them would show another
    discussion.
    """
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)

    response = browser_get(app, f'/comment/{reply.id}')

    assert response.status_code == 200
    assert calls['continue_discussion'] == [((post.id, reply.id), {})]


def test_a_local_post_is_served_as_activitypub_json(app, db_session, monkeypatch):
    """The route adds `@context` to what `post_to_page` returns."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=120'
    assert response.json['type'] == 'Page'
    assert '@context' in response.json
    assert calls['post_to_page'] == [post]


def test_a_post_without_a_slug_links_to_its_numeric_url(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 200
    assert response.headers['Link'] == \
        f'<https://test.piefed.local/post/{post.id}>; rel="alternate"; type="text/html"'


def test_a_post_with_a_slug_links_to_its_slug_url(app, db_session, monkeypatch):
    """The route puts the slug straight after the host, so a slug must begin with '/'."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.slug = '/c/books/p/1/a-post'
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 200
    assert response.headers['Link'] == \
        '<https://test.piefed.local/c/books/p/1/a-post>; rel="alternate"; type="text/html"'


def test_a_post_from_a_non_blocking_author_varies_on_accept_only(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 200
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def test_an_unknown_post_is_404_for_an_activitypub_request(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    seed_actors()

    response = ap_get(app, '/post/999999')

    assert response.status_code == 404


def test_a_post_in_a_local_only_community_is_403(app, db_session, monkeypatch):
    """`private` and `status` are set so that only `local_only` can cause the refusal."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = True
    community.private = False
    post.status = POST_STATUS_PUBLISHED
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 403


def test_a_post_in_a_private_community_is_403(app, db_session, monkeypatch):
    """`local_only` and `status` are set so that only `private` can cause the refusal."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = False
    community.private = True
    post.status = POST_STATUS_PUBLISHED
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 403


def test_an_unpublished_post_is_403(app, db_session, monkeypatch):
    """Both community flags are set to False, so only the status can cause the refusal."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = False
    community.private = False
    post.status = POST_STATUS_REVIEWING
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 403


def test_a_deleted_post_is_410_with_a_tombstone(app, db_session, monkeypatch):
    """ActivityPub 6.11: a peer that fetches again learns the post is gone and can drop its copy."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = f'https://test.piefed.local/post/{post.id}'
    post.deleted = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 410
    assert response.content_type == 'application/activity+json'
    assert response.json['type'] == 'Tombstone'
    assert response.json['formerType'] == 'Page'
    assert response.json['id'] == post.ap_id
    # post_to_page is called only for the type; its Page is not served.
    assert calls['post_to_page'] == [post]
    assert 'content' not in response.json


def test_a_deleted_post_in_a_private_community_is_403_not_410(app, db_session, monkeypatch):
    """A Tombstone must not confirm that a post existed where the caller may not see."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.private = True
    post.deleted = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 403


@pytest.mark.parametrize('path', ['/post/{post}', '/post/{post}/replies', '/post/{post}/context'])
def test_a_post_is_served_to_an_instance_the_author_has_blocked(app, db_session, monkeypatch, path):
    """As a comment is."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    make_instance_block(author, make_instance('blocked.example'))

    response = ap_get(app, path.format(post=post.id), user_agent='Test (+https://blocked.example)')

    assert response.status_code == 200
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'


def signed_ap_get(app, path, signer, user_agent, key_id=None):
    """GET `path` signed with `signer`'s private key, as a peer with authorized fetch would. The signature comes
    from the code that signs this instance's own GETs, whose guard against '.local' hosts is doubled.
    """
    with patch('app.activitypub.signature.is_invalid_get_request_uri', return_value=False):
        uri, headers, body = HttpSignature.signed_request(
            f'https://test.piefed.local{path}', None, signer.private_key,
            key_id or f'{signer.ap_profile_id}#main-key', method='get', send_via_async=True)
    headers['User-Agent'] = user_agent
    with app.test_client() as client:
        return client.get(path, headers=headers)


def test_a_remote_post_redirects_to_its_origin(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    site, instance = seed_actors()
    community = make_community(name='books', host='test.piefed.local')
    author = make_user(instance, 'remoteposter')
    post = make_post(community, author, 'https://peer.example/objects/xyz')
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}')

    assert response.status_code == 301
    assert response.headers['Location'] == 'https://peer.example/objects/xyz'


def test_a_browser_request_for_a_post_delegates_to_show_post(app, db_session, monkeypatch):
    """Only the browser path runs `block_honey_pot`. The client is anonymous, so the sort is 'hot'."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = browser_get(app, f'/post/{post.id}')

    assert response.status_code == 200
    assert calls['block_honey_pot'] == [True]
    assert len(calls['show_post']) == 1
    args, kwargs = calls['show_post'][0]
    assert args == (post.id,)
    assert kwargs['sort'] == 'hot'
    assert kwargs['low_bandwidth'] is False


def test_a_post_request_to_a_post_url_never_takes_the_activitypub_path(app, db_session, monkeypatch):
    """The route accepts POST, but only GET and HEAD are served as ActivityPub."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    with app.test_client() as client:
        response = client.post(f'/post/{post.id}', headers={'Accept': AP_ACCEPT})

    assert response.status_code == 200
    assert len(calls['show_post']) == 1
    assert calls['post_to_page'] == []


def test_a_head_request_for_a_post_returns_an_empty_activitypub_body(app, db_session, monkeypatch):
    """`post_to_page` must not run for a HEAD."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    with app.test_client() as client:
        response = client.head(f'/post/{post.id}', headers={'Accept': AP_ACCEPT})

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert calls['post_to_page'] == []


def test_a_browser_request_for_post_replies_is_400(app, db_session, monkeypatch):
    """A replies collection has no HTML view to send a browser to."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = browser_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 400


def test_post_replies_are_served_as_an_ordered_collection(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = ap_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=120'
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 1
    assert '@context' in response.json
    assert calls['post_replies_for_ap'] == [post.id]


def test_post_replies_are_403_for_a_local_only_community(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.local_only = True
    community.private = False
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 403
    assert calls['post_replies_for_ap'] == []


def test_post_replies_are_403_for_a_private_community(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.private = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 403
    assert calls['post_replies_for_ap'] == []


def test_post_replies_are_403_for_an_unpublished_post(app, db_session, monkeypatch):
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.status = POST_STATUS_REVIEWING
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 403
    assert calls['post_replies_for_ap'] == []


@pytest.mark.parametrize('suffix', ['replies', 'context'])
def test_a_head_request_for_post_replies_or_context_is_answered_by_flask(app, db_session, monkeypatch, suffix):
    """Both routes are GET-only. Flask answers a HEAD by running the view and dropping the body."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    with app.test_client() as client:
        response = client.head(f'/post/{post.id}/{suffix}', headers={'Accept': 'application/activity+json'})

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.data == b''


def test_post_replies_are_410_for_a_deleted_post(app, db_session, monkeypatch):
    """The same answer as for the post itself."""
    calls = _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = f'https://test.piefed.local/post/{post.id}'
    post.deleted = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/replies')

    assert response.status_code == 410
    assert response.json['type'] == 'Tombstone'
    assert calls['post_replies_for_ap'] == []


def test_an_unknown_post_replies_collection_is_404(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    seed_actors()

    response = ap_get(app, '/post/999999/replies')

    assert response.status_code == 404


def test_a_post_context_lists_the_post_and_its_replies(app, db_session, monkeypatch):
    """The post's own URI comes first. Both `ap_id`s are set because the factories leave them None, and a list
    of Nones would prove nothing.
    """
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = 'https://test.piefed.local/post/1'
    reply = make_post_reply(post, author)
    reply.ap_id = 'https://test.piefed.local/comment/1'
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=120'
    assert response.headers['Vary'] == 'Accept, Accept-Encoding'
    assert response.json['type'] == 'OrderedCollection'
    assert response.json['totalItems'] == 2
    assert response.json['orderedItems'] == ['https://test.piefed.local/post/1',
                                             'https://test.piefed.local/comment/1']
    assert response.json['name'] == 'a post'


def test_a_post_context_attributes_itself_to_the_community(app, db_session, monkeypatch):
    """The context belongs to the community, not to the post's author."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = 'https://test.piefed.local/post/1'
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 200
    assert response.json['attributedTo'] == community.profile_id()
    assert response.json['audience'] == community.profile_id()
    assert response.json['id'] == f'{post.public_url()}/context'
    assert response.json['attributedTo'] != post.public_url()


def test_a_deleted_post_context_is_410_with_a_tombstone(app, db_session, monkeypatch):
    """The same answer as for the post itself."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = f'https://test.piefed.local/post/{post.id}'
    post.deleted = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 410
    assert response.json['type'] == 'Tombstone'


def test_a_post_context_is_403_for_a_local_only_community(app, db_session, monkeypatch):
    """The refusal must not carry the post's title."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post(title='secret title')
    community.local_only = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 403
    assert 'secret title' not in response.get_data(as_text=True)


def test_a_post_context_is_403_for_a_private_community(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    community.private = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 403


def test_a_post_context_is_403_for_an_unpublished_post(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.status = POST_STATUS_REVIEWING
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 403


def test_a_post_context_omits_deleted_replies(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = 'https://test.piefed.local/post/1'
    kept = make_post_reply(post, author, body='kept')
    kept.ap_id = 'https://test.piefed.local/comment/kept'
    gone = make_post_reply(post, author, body='gone')
    gone.ap_id = 'https://test.piefed.local/comment/gone'
    gone.deleted = True
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 200
    assert response.json['totalItems'] == 2
    assert 'https://test.piefed.local/comment/gone' not in response.json['orderedItems']


def test_a_post_context_omits_another_posts_replies(app, db_session, monkeypatch):
    """Every other test here seeds one post, so only this one exercises the `post_id` filter."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()
    post.ap_id = 'https://test.piefed.local/post/1'
    mine = make_post_reply(post, author, body='mine')
    mine.ap_id = 'https://test.piefed.local/comment/mine'

    other = make_post(community, author, None, title='another post')
    other.ap_id = 'https://test.piefed.local/post/2'
    theirs = make_post_reply(other, author, body='theirs')
    theirs.ap_id = 'https://test.piefed.local/comment/theirs'
    db.session.commit()

    response = ap_get(app, f'/post/{post.id}/context')

    assert response.status_code == 200
    assert response.json['totalItems'] == 2
    assert response.json['orderedItems'] == ['https://test.piefed.local/post/1',
                                             'https://test.piefed.local/comment/mine']
    assert 'https://test.piefed.local/comment/theirs' not in response.json['orderedItems']


def test_a_browser_request_for_a_post_context_is_400(app, db_session, monkeypatch):
    """A 400, not a 404: the post exists, but a context has no HTML view."""
    _double_the_delegates(monkeypatch)
    community, author, post = seed_local_post()

    response = browser_get(app, f'/post/{post.id}/context')

    assert response.status_code == 400


def test_an_unknown_post_context_is_404(app, db_session, monkeypatch):
    _double_the_delegates(monkeypatch)
    seed_actors()

    response = ap_get(app, '/post/999999/context')

    assert response.status_code == 404


@pytest.mark.parametrize('path', ['/post/{post}', '/post/{post}/replies', '/post/{post}/context',
                                  '/comment/{reply}'])
def test_a_get_from_an_unknown_instance_creates_no_instance_row(app, db_session, monkeypatch, path):
    """The User-Agent is the requester's claim, so it must not create an Instance row or start a profile fetch."""
    _double_the_delegates(monkeypatch)
    spawned = []
    monkeypatch.setattr(activitypub_util, 'new_instance_profile', lambda instance_id: spawned.append(instance_id))
    community, author, post = seed_local_post()
    reply = make_post_reply(post, author)

    response = ap_get(app, path.format(post=post.id, reply=reply.id),
                      user_agent='Test (+https://unknown.example)')

    assert response.status_code == 200
    assert db.session.query(Instance).filter_by(domain='unknown.example').first() is None
    assert spawned == []


def test_a_logged_activity_is_served_as_its_stored_json(app, db_session):
    """`activity_id` is matched as a full URI, so the row carries the whole of it."""
    seed_actors()
    make_activitypub_log('https://test.piefed.local/activities/announce/abc123',
                         activity_type='Announce',
                         activity_json='{"type": "Announce", "id": "https://test.piefed.local/activities/announce/abc123", "to": ["https://www.w3.org/ns/activitystreams#Public"]}')

    with app.test_client() as client:
        response = client.get('/activities/announce/abc123')

    assert response.status_code == 200
    assert response.content_type == 'application/activity+json'
    assert response.headers['Cache-Control'] == 'public, max-age=120'
    assert response.json['type'] == 'Announce'


def test_a_logged_activity_with_no_json_is_refused(app, db_session):
    """A row with no document has no addressing, so nobody is entitled to it."""
    seed_actors()
    make_activitypub_log('https://test.piefed.local/activities/announce/nojson',
                         activity_json=None)

    with app.test_client() as client:
        response = client.get('/activities/announce/nojson')

    assert response.status_code == 404
    assert response.headers['Cache-Control'] == 'no-store'


def test_an_unlogged_activity_is_404_and_not_cached(app, db_session):
    """A peer may ask just before the row is written, so a miss must not be cached."""
    seed_actors()

    with app.test_client() as client:
        response = client.get('/activities/announce/missing')

    assert response.status_code == 404
    assert response.headers['Cache-Control'] == 'no-store'


def test_a_successful_activity_result_is_ok(app, db_session):
    """The path after /activity_result/ is the stored `activity_id` without its scheme."""
    seed_actors()
    make_activitypub_log('https://peer.example/activities/announce/abc',
                         result='success')

    with app.test_client() as client:
        response = client.get('/activity_result/peer.example/activities/announce/abc')

    assert response.status_code == 200
    assert response.json == 'Ok'


def test_a_failed_activity_result_reports_the_result_but_not_the_exception(app, db_session):
    """This route has no authentication and the activity id is the peer's choice, so the exception text would
    hand internal details to whoever caused the failure. The seeded message looks like a real one, path and
    constraint name included.
    """
    seed_actors()
    make_activitypub_log('https://peer.example/activities/announce/boom',
                         result='failure',
                         exception_message="IntegrityError at app/activitypub/util.py:1214: duplicate key value violates unique constraint \"user_ap_id_key\"")

    with app.test_client() as client:
        response = client.get('/activity_result/peer.example/activities/announce/boom')

    assert response.status_code == 200
    assert response.json == {'error': 'failure'}
    assert 'app/activitypub/util.py' not in response.get_data(as_text=True)
    assert 'user_ap_id_key' not in response.get_data(as_text=True)


def test_an_unknown_activity_result_is_404(app, db_session):
    seed_actors()

    with app.test_client() as client:
        response = client.get('/activity_result/peer.example/activities/announce/nope')

    assert response.status_code == 404
