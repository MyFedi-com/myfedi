"""C2S stage 9, link posts through the outbox (spec docs/superpowers/specs/2026-12-20-c2s-link-posts-design.md §5): a
post whose object names a link, in Lemmy's `attachment` shape or as `url`, is a link post; replies and direct
messages share no link."""
import json
from itertools import count

import pytest

import app.activitypub.actor as activitypub_actor
from app import db
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_LINK
from app.models import ChatMessage, Post, PostReply
from app.oauth_server import tokens
from tests.factories import make_community, make_post, make_user

_SERIAL = count()
AS = 'application/activity+json'
LINK = 'https://recipes.example/pie'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):   # nothing named in an activity is fetched as an actor (spec §5, C3)
        raise AssertionError('the C2S API fetched an actor')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    previews = []
    monkeypatch.setattr('app.shared.post.opengraph_parse', lambda url: previews.append(url))   # a link's preview
    monkeypatch.setattr('app.shared.post.is_image_url', lambda url: False)   # its HEAD, as for any link post
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'linkme', local=True, with_keys=True)
    other = make_user(None, 'linkother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    cooking = make_community('linkcooking')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    return {'me': me, 'other': other, 'cooking': cooking, 'token': access, 'client': app.test_client(),
            'previews': previews}


def _send(world, body):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {world['token']}"})


def _page(world, content='Worth a read.', **fields) -> dict:
    body = {'type': 'Page', 'name': 'Best pie', 'to': [world['cooking'].public_url()], **fields}
    if content is not None:
        body['source'] = {'content': content, 'mediaType': 'text/markdown'}
    return body


def _made(response) -> Post:
    assert response.status_code == 201, response.get_data(as_text=True)
    return Post.query.filter_by(ap_id=response.get_json()['object']['id']).one()


# ------------------------------------------------------------------------------------------------------- P1, P4


@pytest.mark.parametrize('fields', [
    {'attachment': [{'type': 'Link', 'href': LINK}]},
    {'attachment': {'type': 'Link', 'href': f'  {LINK} '}},
    # an empty Link is skipped; since stage 20 anything but a Link names a picture (c2s-media-upload-design U5)
    {'attachment': [{'type': 'Link', 'href': ''}, {'type': 'Link', 'href': LINK}]},
    {'url': LINK},
    {'url': {'type': 'Link', 'href': LINK}},
    {'attachment': [{'type': 'Link', 'href': LINK}], 'url': 'https://other.example/'},   # the attachment wins
])
def test_a_page_naming_a_link_is_a_link_post(world, fields):
    response = _send(world, _page(world, **fields))
    post = _made(response)
    assert (post.type, post.url, post.title, post.body) == (POST_TYPE_LINK, LINK, 'Best pie', 'Worth a read.')
    assert response.get_json()['object']['attachment'] == [{'type': 'Link', 'href': LINK}]   # P4
    assert world['previews'] == [LINK]


@pytest.mark.parametrize('fields', [{}, {'url': ['https://a.example/']}, {'url': {'type': 'Image', 'href': LINK}},
                                    {'attachment': [{'type': 'Link'}]}, {'url': '   '}])
def test_without_a_link_it_is_a_text_post(world, fields):
    post = _made(_send(world, _page(world, **fields)))
    assert (post.type, post.url) == (POST_TYPE_ARTICLE, None)


def test_a_link_that_is_not_http_is_refused(world):
    response = _send(world, _page(world, attachment=[{'type': 'Link', 'href': 'javascript:alert(1)'}]))
    assert (response.status_code, response.get_json()) == (422, {'error': 'url must be an http:// or https:// url'})
    assert Post.query.filter_by(title='Best pie').count() == 0


# ------------------------------------------------------------------------------------------------------------ P2


def test_a_link_post_may_have_no_body(world):
    post = _made(_send(world, _page(world, content=None, attachment=[{'type': 'Link', 'href': LINK}])))
    assert (post.type, post.url, post.title, post.body) == (POST_TYPE_LINK, LINK, 'Best pie', '')


def test_a_link_post_with_neither_name_nor_body_is_refused(world):
    body = _page(world, content=None, attachment=[{'type': 'Link', 'href': LINK}])
    del body['name']
    response = _send(world, body)
    assert (response.status_code, response.get_json()) == (422, {'error': "Validation failed: Title can't be blank"})


def test_a_post_without_a_link_still_needs_text(world):
    response = _send(world, _page(world, content=None))
    assert (response.status_code, response.get_json()) == (422, {'error': "Validation failed: Text can't be blank"})


# ------------------------------------------------------------------------------------------------------------ P3


def test_a_reply_shares_no_link(world):
    post = make_post(world['cooking'], world['other'], ap_id=f'https://test.piefed.local/post/lk{next(_SERIAL)}')
    body = {'type': 'Note', 'inReplyTo': post.ap_id, 'source': {'content': 'Yes', 'mediaType': 'text/plain'},
            'attachment': [{'type': 'Link', 'href': LINK}]}
    assert _send(world, body).status_code == 201
    assert PostReply.query.filter_by(post_id=post.id).one().body == 'Yes'
    empty = {'type': 'Note', 'inReplyTo': post.ap_id, 'attachment': [{'type': 'Link', 'href': LINK}]}
    assert _send(world, empty).get_json() == {'error': "Validation failed: Text can't be blank"}
    assert world['previews'] == []


def test_a_direct_message_shares_no_link(world):
    world['me'].created = world['me'].created.replace(year=2020)   # a new account may not message yet
    db.session.commit()
    body = {'type': 'Note', 'to': [world['other'].public_url()], 'attachment': [{'type': 'Link', 'href': LINK}],
            'source': {'content': 'Look', 'mediaType': 'text/plain'}}
    assert _send(world, body).status_code == 201
    assert ChatMessage.query.filter_by(sender_id=world['me'].id).one().body == 'Look'
    del body['source']
    response = _send(world, body)
    assert (response.status_code, response.get_json()) == (422, {'error': "Validation failed: Text can't be blank"})
