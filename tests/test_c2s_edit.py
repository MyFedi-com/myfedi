"""C2S stage 10, editing through the outbox (spec docs/superpowers/specs/2026-12-20-c2s-edit-design.md §5): an Update
names the owner's post, comment or direct message, and the fields it names replace the stored ones (E1-E5)."""
import json

import pytest

import app.activitypub.actor as activitypub_actor
import app.activitypub.c2s as c2s
from app import db
from app.constants import CONTENT_WARNING_MAX, POST_TYPE_ARTICLE, POST_TYPE_IMAGE, POST_TYPE_LINK
from app.models import ChatMessage, Language, Post, PostReply
from app.oauth_server import tokens
from tests.factories import make_community, make_user, make_user_block

AS = 'application/activity+json'
LINK = 'https://recipes.example/pie'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    def no_fetch(*args, **kwargs):   # nothing named in an activity is fetched as an actor (spec §5, C3)
        raise AssertionError('the C2S API fetched an actor')
    monkeypatch.setattr(activitypub_actor, 'create_actor_from_remote', no_fetch)
    monkeypatch.setattr('app.shared.post.opengraph_parse', lambda url: None)   # a link's preview
    monkeypatch.setattr('app.shared.post.is_image_url', lambda url: False)   # its HEAD, as for any link post
    tasks = []
    record = lambda name, **kwargs: tasks.append(name)   # noqa: E731
    monkeypatch.setattr('app.shared.post.task_selector', record)
    monkeypatch.setattr('app.shared.reply.task_selector', record)
    monkeypatch.setattr(c2s, 'update_message', lambda message: tasks.append(('message', message.id)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    me = make_user(None, 'editme', local=True, with_keys=True)
    other = make_user(None, 'editother', local=True, with_keys=True)
    for person in (me, other):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    me.created = me.created.replace(year=2020)   # a new account may not message yet
    cooking = make_community('editcooking')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, me, 'read write follow')
    narrow, _refresh = tokens.issue_token(registered, me, 'read')
    return {'me': me, 'other': other, 'cooking': cooking, 'token': access, 'narrow': narrow,
            'client': app.test_client(), 'tasks': tasks}


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['token']}"})


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _text(text):
    return {'source': {'content': text, 'mediaType': 'text/markdown'}}


def _post(world, link=None, title='Best pie', text='Worth a read.') -> Post:
    body = {'type': 'Page', 'name': title, 'to': [world['cooking'].public_url()], **_text(text)}
    if link:
        body['attachment'] = [{'type': 'Link', 'href': link}]
    created = _ok(_send(world, body))
    world['tasks'].clear()
    return Post.query.filter_by(ap_id=created['object']['id']).one()


def _update(world, row_id, token=None, **fields):
    return _send(world, {'type': 'Update', 'object': {'type': 'Page', 'id': row_id, **fields}}, token)


def _fresh(row):
    db.session.expire_all()
    return db.session.get(type(row), row.id)


# ------------------------------------------------------------------------------------------------------------ E1


def test_an_update_edits_the_owners_post_and_answers_it(world):
    post = _post(world)
    answer = _ok(_update(world, post.ap_id, **_text('Better now.')))
    post = _fresh(post)
    assert (post.title, post.body, post.type) == ('Best pie', 'Better now.', POST_TYPE_ARTICLE)   # E2: title kept
    assert answer['type'] == 'Update' and answer['actor'] == world['me'].public_url()   # E5
    assert answer['object']['id'] == post.ap_id and answer['object']['name'] == 'Best pie'
    assert 'Better now.' in answer['object']['content'] and answer['object']['updated']
    assert world['tasks'] == ['edit_post']   # E4: federated by the shared action


def test_another_persons_post_is_not_allowed_and_unknown_things_are_unknown(world):
    theirs = _post(world)
    theirs.user_id = world['other'].id
    db.session.commit()
    _refused(_update(world, theirs.ap_id, **_text('mine now')), 403, 'This action is not allowed')
    for named in ('https://test.piefed.local/post/999999', None, 7):
        _refused(_update(world, named, **_text('x')), 422, 'unknown object')
    assert _fresh(theirs).body == 'Worth a read.'


def test_an_update_needs_an_embedded_object(world):
    post = _post(world)
    for obj in (post.ap_id, {'type': 'Group', 'id': post.ap_id}, None):   # a Person is the owner's profile (stage 19)
        _refused(_send(world, {'type': 'Update', 'object': obj}), 422, 'an Update needs a Note, Article or Page')
    body = {'type': 'Update', 'object': {'type': 'Note', 'id': post.ap_id, 'attributedTo':
                                         world['other'].public_url(), **_text('x')}}
    _refused(_send(world, body), 403, 'the activity names another actor')


def test_editing_needs_write_statuses(world):
    post = _post(world)
    response = _update(world, post.ap_id, token=world['narrow'], **_text('x'))
    assert response.status_code == 403
    assert _fresh(post).body == 'Worth a read.'


# ------------------------------------------------------------------------------------------------------------ E2


def test_a_name_retitles_and_a_blank_one_is_refused(world):
    post = _post(world)
    _ok(_update(world, post.ap_id, name='  Even   better pie '))
    post = _fresh(post)
    assert (post.title, post.body) == ('Even better pie', 'Worth a read.')   # text kept
    for name in ('  ', None, 3):
        _refused(_update(world, post.ap_id, name=name), 422, "Validation failed: Title can't be blank")
    assert _fresh(post).title == 'Even better pie'


def test_a_link_is_set_and_changed_but_not_removed(world):
    post = _post(world)
    _ok(_update(world, post.ap_id, attachment=[{'type': 'Link', 'href': LINK}]))
    post = _fresh(post)
    assert (post.type, post.url, post.body) == (POST_TYPE_LINK, LINK, 'Worth a read.')
    _ok(_update(world, post.ap_id, url='https://other.example/'))
    assert _fresh(post).url == 'https://other.example/'
    _ok(_update(world, post.ap_id, attachment={'type': 'Link', 'href': LINK}))
    assert (_fresh(post).type, _fresh(post).url) == (POST_TYPE_LINK, LINK)
    for fields in ({'attachment': []}, {'url': None}, {'url': '  '}, {'attachment': [{'type': 'Image', 'url': LINK}]}):
        _refused(_update(world, post.ap_id, **fields), 422, "Validation failed: This post's link can't be removed")
    assert (_fresh(post).type, _fresh(post).url) == (POST_TYPE_LINK, LINK)
    text_only = _post(world)
    _ok(_update(world, text_only.ap_id, attachment=[]))   # a text post has no link to remove: nothing changes
    assert (_fresh(text_only).type, _fresh(text_only).url) == (POST_TYPE_ARTICLE, None)


def test_a_link_that_is_not_http_is_refused_and_nothing_changes(world):
    post = _post(world)
    response = _update(world, post.ap_id, name='New', attachment=[{'type': 'Link', 'href': 'javascript:alert(1)'}])
    assert (response.status_code, response.get_json()) == (422, {'error': 'url must be an http:// or https:// url'})
    post = _fresh(post)
    assert (post.title, post.url) == ('Best pie', None)


def test_only_a_text_or_link_posts_link_can_change(world):
    post = _post(world)
    post.type = POST_TYPE_IMAGE
    post.url = 'https://test.piefed.local/static/a.png'
    db.session.commit()
    response = _update(world, post.ap_id, attachment=[{'type': 'Link', 'href': LINK}])
    _refused(response, 422, "Validation failed: This post's link can't be changed")
    _ok(_update(world, post.ap_id, **_text('A new caption.')))   # its text still can
    post = _fresh(post)
    assert (post.type, post.url, post.body) == (POST_TYPE_IMAGE, 'https://test.piefed.local/static/a.png',
                                                'A new caption.')


def test_a_microblog_post_is_retitled_from_its_new_text(world):
    created = _ok(_send(world, {'type': 'Note', 'to': [c2s.PUBLIC], **_text('First words here. And more.')}))
    post = Post.query.filter_by(ap_id=created['object']['id']).one()
    _ok(_update(world, post.ap_id, **_text('Second thoughts entirely. Then more.')))
    post = _fresh(post)
    assert post.title.startswith('Second thoughts entirely') and post.body.startswith('Second thoughts')
    _ok(_update(world, post.ap_id, sensitive=True))   # no text: the title stays
    post = _fresh(post)
    assert post.title.startswith('Second thoughts entirely') and post.nsfw is True


def test_the_warning_language_and_html_content(world):
    post = _post(world)
    language = Language(code='eo', name='Esperanto')
    db.session.add(language)
    db.session.commit()
    _ok(_update(world, post.ap_id, summary='spoilers', contentMap={language.code: '<p>In <b>HTML</b>.</p>'}))
    post = _fresh(post)
    assert (post.content_warning, post.language_id, post.body.strip()) == ('spoilers', language.id, 'In HTML.')
    _ok(_update(world, post.ap_id, summary='  ', contentMap={'zz-unknown': '<p>Again.</p>'}))
    post = _fresh(post)
    assert (post.content_warning, post.language_id, post.body.strip()) == (None, language.id, 'Again.')
    _ok(_update(world, post.ap_id, summary=5, content='<p>Plain content.</p>'))
    assert (_fresh(post).content_warning, _fresh(post).body.strip()) == (None, 'Plain content.')


def test_an_edited_warning_is_at_most_the_websites_length(world):
    post = _post(world)
    _ok(_update(world, post.ap_id, summary='spoilers'))
    _refused(_update(world, post.ap_id, summary='w' * (CONTENT_WARNING_MAX + 1)), 422,
             f'Validation failed: Content warning is longer than {CONTENT_WARNING_MAX} characters')
    assert _fresh(post).content_warning == 'spoilers'
    _ok(_update(world, post.ap_id, summary='w' * CONTENT_WARNING_MAX))
    assert _fresh(post).content_warning == 'w' * CONTENT_WARNING_MAX


def test_a_comment_takes_new_text_and_ignores_title_and_link(world):
    post = _post(world)
    created = _ok(_send(world, {'type': 'Note', 'inReplyTo': post.ap_id, **_text('A first reply.')}))
    reply = PostReply.query.filter_by(ap_id=created['object']['id']).one()
    world['tasks'].clear()
    answer = _ok(_update(world, reply.ap_id, name='ignored', attachment=[{'type': 'Link', 'href': LINK}],
                         summary='careful', **_text('An edited reply.')))
    reply = _fresh(reply)
    assert (reply.body, reply.content_warning) == ('An edited reply.', 'careful')
    assert answer['object']['id'] == reply.ap_id and answer['object']['updated']
    assert world['tasks'] == ['edit_reply']
    _ok(_update(world, reply.ap_id, name='only a name'))   # nothing a comment has: kept as it is
    assert _fresh(reply).body == 'An edited reply.'


def test_a_direct_message_takes_new_text(world):
    created = _ok(_send(world, {'type': 'Note', 'to': [world['other'].public_url()], **_text('Hello there')}))
    message = ChatMessage.query.filter_by(ap_id=created['object']['id']).one()
    answer = _ok(_update(world, message.ap_id, attachment=[{'type': 'Link', 'href': LINK}], **_text('Hello again')))
    message = _fresh(message)
    assert message.body == 'Hello again' and 'Hello again' in message.body_html
    assert answer['object'] == {'type': 'Note', 'id': message.ap_id, 'attributedTo': world['me'].public_url(),
                                'content': message.body_html, 'to': [world['other'].public_url()],
                                'updated': answer['object']['updated']}
    assert world['tasks'] == [('message', message.id)]   # E4: federated as the alpha API's edit is
    _refused(_update(world, message.ap_id, **_text('  ')), 422, "Validation failed: Text can't be blank")


def test_someone_elses_or_a_deleted_direct_message_is_unknown(world):
    created = _ok(_send(world, {'type': 'Note', 'to': [world['other'].public_url()], **_text('Hello there')}))
    message = ChatMessage.query.filter_by(ap_id=created['object']['id']).one()
    message.deleted = True
    db.session.commit()
    _refused(_update(world, message.ap_id, **_text('x')), 422, 'unknown object')
    message.deleted, message.sender_id = False, world['other'].id
    db.session.commit()
    _refused(_update(world, message.ap_id, **_text('x')), 422, 'unknown object')


def test_a_message_to_nobody_answers_with_no_addressee(world):
    created = _ok(_send(world, {'type': 'Note', 'to': [world['other'].public_url()], **_text('Hello there')}))
    message = ChatMessage.query.filter_by(ap_id=created['object']['id']).one()
    message.recipient_id = None
    db.session.commit()
    assert _ok(_update(world, message.ap_id, **_text('Still here')))['object']['to'] == []


def test_the_update_is_addressed_as_its_object_never_as_the_client_says(world):
    # E5: the logged Update embeds the edited object, so it is served only to the object's own readers
    created = _ok(_send(world, {'type': 'Note', 'to': [world['other'].public_url()], **_text('Hello there')}))
    message = ChatMessage.query.filter_by(ap_id=created['object']['id']).one()
    body = {'type': 'Update', 'to': [c2s.PUBLIC], 'cc': [c2s.PUBLIC], 'audience': c2s.PUBLIC,
            'object': {'type': 'Note', 'id': message.ap_id, **_text('Secret now')}}
    answer = _ok(_send(world, body))
    assert (answer['to'], 'cc' in answer, 'audience' in answer) == ([world['other'].public_url()], False, False)
    followers = world['me'].followers_url()
    made = _ok(_send(world, {'type': 'Note', 'to': [followers], **_text('Only for followers.')}))
    post = Post.query.filter_by(ap_id=made['object']['id']).one()
    body = {'type': 'Update', 'to': [c2s.PUBLIC], 'object': {'type': 'Note', 'id': post.ap_id, **_text('Still theirs.')}}
    answer = _ok(_send(world, body))
    assert c2s.PUBLIC not in answer.get('to', []) + answer.get('cc', [])
    assert followers in answer.get('to', []) + answer.get('cc', [])
    public = _post(world)
    answer = _ok(_send(world, {'type': 'Update', 'to': [world['other'].public_url()],
                               'object': {'type': 'Page', 'id': public.ap_id, **_text('Open to all.')}}))
    assert (answer['to'], answer['cc']) == ([c2s.PUBLIC], [world['cooking'].public_url()])


def test_a_direct_message_cannot_be_edited_past_a_block(world):
    # E3: an edit reaches the recipient as a message does, so the rule for sending one applies
    created = _ok(_send(world, {'type': 'Note', 'to': [world['other'].public_url()], **_text('Hello there')}))
    message = ChatMessage.query.filter_by(ap_id=created['object']['id']).one()
    make_user_block(world['other'], world['me'])
    db.session.commit()
    _refused(_update(world, message.ap_id, **_text('Notice me')), 403, 'You cannot message this account.')
    assert (_fresh(message).body, world['tasks']) == ('Hello there', [])


# ------------------------------------------------------------------------------------------------------------ E3


def test_text_cannot_be_emptied_unless_the_post_has_a_link(world):
    post = _post(world)
    _refused(_update(world, post.ap_id, **_text('   ')), 422, "Validation failed: Text can't be blank")
    _refused(_update(world, post.ap_id, **_text('x' * (c2s.MAX_CHARACTERS + 1))), 422,
             f'Validation failed: Text is longer than {c2s.MAX_CHARACTERS} characters')
    assert _fresh(post).body == 'Worth a read.'
    linked = _post(world, link=LINK)
    _ok(_update(world, linked.ap_id, **_text('')))   # a link post may have no body
    assert (_fresh(linked).body, _fresh(linked).url) == ('', LINK)
    _refused(_update(world, linked.ap_id, **_text('x' * (c2s.MAX_CHARACTERS + 1))), 422,
             f'Validation failed: Text is longer than {c2s.MAX_CHARACTERS} characters')
    assert _fresh(linked).url == LINK
