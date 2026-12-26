"""C2S stage 11, the owner's direct messages (spec docs/superpowers/specs/2026-12-20-c2s-messages-design.md §5): the
conversations they are in and each one's messages, read with their token, and what the outbox does with them."""
import json
from urllib.parse import quote

import pytest

import app.activitypub.c2s as c2s
import app.activitypub.routes as ap_routes
from app import db
from app.activitypub.entitlement import BEARER_READ_ENDPOINTS, MINIMAL_ACTOR_FIELDS
from app.chat import membership
from app.constants import NOTIF_MESSAGE
from app.models import ActivityPubLog, ChatMessage, Conversation, File, Notification, Site, User
from app.oauth_server import tokens
from tests.factories import make_community, make_conversation, make_user, make_user_block

AS = 'application/activity+json'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    tasks = []
    monkeypatch.setattr(c2s, 'task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    people = {name: make_user(None, f'dm{name}', local=True, with_keys=True) for name in ('me', 'other', 'third')}
    for person in people.values():
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
        person.created = person.created.replace(year=2020)   # a new account may not message yet
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, people['me'], 'read:statuses write:statuses')
    return {**people, 'app': registered, 'token': access, 'client': app.test_client(), 'tasks': tasks}


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _base(world) -> str:
    return f"{world['me'].public_url()}/conversations"


def _read(world, address) -> dict:
    response = _get(world, address.replace('https://test.piefed.local', ''), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.mimetype == AS and response.headers['Cache-Control'] == 'private, no-store'
    return response.get_json()


def _items(world, address=None) -> list[dict]:
    return _read(world, f'{address or _base(world)}?page=true')['orderedItems']


def _message(conversation, sender, recipient, body='Hello', **columns) -> ChatMessage:
    message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id, conversation_id=conversation.id, body=body,
                          body_html=f'<p>{body}</p>', read=False)
    db.session.add(message)
    db.session.flush()
    message.ap_id = f'https://test.piefed.local/private_message/{message.id}'
    for name, value in columns.items():
        setattr(message, name, value)
    db.session.commit()
    return message


def _talk(world, person='other', body='Hello') -> tuple[Conversation, ChatMessage]:
    """A conversation in which `person` wrote to the owner."""
    conversation = make_conversation(world[person], world['me'])
    return conversation, _message(conversation, world[person], world['me'], body)


def _send(world, body, token=None):
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['token']}"})


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _unknown(response):
    assert (response.status_code, response.get_json()) == (422, {'error': 'unknown object'})


# ------------------------------------------------------------------------------------------------- M1 and M2


def test_the_person_names_their_conversations_and_defines_the_terms(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['conversations'] == _base(world) and _base(world) in document['streams']
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['conversations']['@type'] == terms['message']['@type'] == '@id'
    assert terms['request']['@type'] == 'xsd:boolean' and {'participants', 'latest'} <= set(terms)


def test_secure_modes_minimal_person_document_names_them(world):
    assert 'conversations' in MINIMAL_ACTOR_FIELDS
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['conversations'] == _base(world) and 'streams' not in document


def test_the_collection_names_its_first_page(world):
    document = _read(world, _base(world))
    assert (document['type'], document['id'], document['first']) == \
        ('OrderedCollection', _base(world), f'{_base(world)}?page=true')
    page = _read(world, document['first'])
    assert (page['type'], page['partOf'], page['orderedItems']) == ('OrderedCollectionPage', _base(world), [])
    assert 'next' not in page


def test_pages_lead_on_newest_activity_first(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 1)
    first, _ = _talk(world, 'other')
    second, _ = _talk(world, 'third')
    first.updated_at = second.updated_at.replace(year=second.updated_at.year + 1)
    db.session.commit()
    page = _read(world, f'{_base(world)}?page=true')
    assert [item['id'] for item in page['orderedItems']] == [f'{_base(world)}/{first.id}']
    assert page['next'] == f'{_base(world)}?page=true&max_id={first.id}'
    page = _read(world, page['next'])
    assert [item['id'] for item in page['orderedItems']] == [f'{_base(world)}/{second.id}']
    assert page['id'] == f'{_base(world)}?page=true&max_id={first.id}' and 'next' not in page


def test_only_the_owners_shown_conversations_are_listed(world):
    hidden, _ = _talk(world, 'other')
    left, _ = _talk(world, 'third')
    membership.update_member(hidden.id, world['me'].id, hidden=True)
    membership.update_member(left.id, world['me'].id, joined=False)
    theirs = make_conversation(world['other'], world['third'])
    _message(theirs, world['other'], world['third'])
    make_conversation(world['me'], world['third'])   # holds no message
    assert _items(world) == []


# ------------------------------------------------------------------------------------------------- M3 to M5


def test_a_conversation_names_the_other_person_its_latest_message_and_what_is_unread(world):
    conversation, _ = _talk(world, body='First')
    latest = _message(conversation, world['other'], world['me'], 'Second')
    world['other'].title = 'Olive Other'
    db.session.commit()
    item, = _items(world)
    address = f'{_base(world)}/{conversation.id}'
    assert (item['type'], item['id'], item['first']) == ('OrderedCollection', address, f'{address}?page=true')
    assert item['participants'] == [{'type': 'Person', 'id': world['other'].public_url(), 'name': 'Olive Other',
                                     'preferredUsername': 'dmother', 'url': world['other'].public_url()}]
    assert item['latest']['object']['id'] == latest.ap_id and item['latest']['object']['content'] == '<p>Second</p>'
    assert item['unread'] is True and 'request' not in item


def test_a_bot_with_a_picture_is_a_service_with_an_icon(world):
    _talk(world)
    icon = File(source_url='https://test.piefed.local/static/media/a.png')   # ours (media M4)
    db.session.add(icon)
    db.session.flush()
    world['other'].bot, world['other'].avatar_id = True, icon.id
    db.session.commit()
    person, = _items(world)[0]['participants']
    assert person['type'] == 'Service' and person['icon']['type'] == 'Image'
    assert person['icon']['url'].startswith('https://')


def test_a_request_is_marked_and_a_read_conversation_is_not_unread(world):
    conversation, message = _talk(world)
    membership.update_member(conversation.id, world['me'].id, state=membership.REQUEST)
    message.read = True
    db.session.commit()
    item, = _items(world)
    assert item['request'] is True and 'unread' not in item


def test_messages_are_newest_first_with_the_source_of_the_owners_own(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 2)
    conversation, first = _talk(world, body='One')
    _message(conversation, world['other'], world['me'], 'Gone', deleted=True)
    mine = _message(conversation, world['me'], world['other'], 'Two')
    last = _message(conversation, world['other'], world['me'], 'Three', read=True)
    address = f'{_base(world)}/{conversation.id}'
    document = _read(world, address)
    assert document['id'] == address and document['first'] == f'{address}?page=true' and '@context' in document
    page = _read(world, document['first'])
    assert page['partOf'] == address
    assert [item['object']['id'] for item in page['orderedItems']] == [last.ap_id, mine.ap_id]
    theirs, own = page['orderedItems']
    assert 'unread' not in theirs and 'source' not in theirs['object'] and 'unread' not in own
    assert own['type'] == 'Create' and own['actor'] == own['object']['attributedTo'] == world['me'].public_url()
    assert own['to'] == own['object']['to'] == [world['other'].public_url()] and 'id' not in own
    assert own['object']['source'] == {'content': 'Two', 'mediaType': 'text/markdown'}
    assert own['message'] == f'{address}#{mine.id}' and own['published'] == own['object']['published']
    assert page['next'] == f'{address}?page=true&max_id={mine.id}'
    page = _read(world, page['next'])
    assert [(item['object']['id'], item['unread']) for item in page['orderedItems']] == [(first.ap_id, True)]
    assert 'next' not in page and page['id'].endswith(f'max_id={mine.id}')


def test_a_messages_pictures_are_attached(world):
    conversation, message = _talk(world)
    message.files.append(File(source_url='https://test.piefed.local/static/media/pie.png', alt_text='A pie'))   # ours (media M2)
    db.session.commit()
    attachment, = _items(world, f'{_base(world)}/{conversation.id}')[0]['object']['attachment']
    assert attachment['url'] == 'https://test.piefed.local/static/media/pie.png'


def test_a_conversation_whose_only_message_is_to_nobody_names_no_latest(world):
    conversation, message = _talk(world)
    message.recipient_id = None   # D761: the column is nullable
    db.session.commit()
    item, = _items(world)
    assert 'latest' not in item and 'unread' not in item
    assert _items(world, f'{_base(world)}/{conversation.id}') == []


def test_a_conversation_the_owner_is_not_in_is_not_found(world):
    theirs = make_conversation(world['other'], world['third'])
    _message(theirs, world['other'], world['third'])
    left, _ = _talk(world)
    membership.update_member(left.id, world['me'].id, joined=False)
    for number in (theirs.id, left.id, 999999, 2 ** 31):
        path = f"/u/{world['me'].user_name}/conversations/{number}"
        assert [_get(world, path + query, world['token']).status_code for query in ('', '?page=true')] == [404, 404]


# ------------------------------------------------------------------------------------------------- M6 and M7


def test_with_finds_the_conversation_with_one_person(world):
    conversation, _ = _talk(world)
    _talk(world, 'third')
    membership.update_member(conversation.id, world['me'].id, hidden=True)

    def found(url):
        page = _read(world, f"{_base(world)}?page=true&with={quote(url, safe='')}")
        assert page['id'] == f"{_base(world)}?page=true&with={quote(url, safe='')}" and 'next' not in page
        return [item['id'] for item in page['orderedItems']]
    assert found(world['other'].public_url()) == [f'{_base(world)}/{conversation.id}']
    membership.update_member(conversation.id, world['me'].id, joined=False)
    community = make_community('dmcommunity')
    db.session.commit()
    for url in (world['other'].public_url(), world['me'].public_url(), community.public_url(),
                'https://nowhere.example/u/x', 'not a url'):
        assert found(url) == []


@pytest.mark.parametrize('path', ['conversations', 'conversations/1'])
def test_only_the_owner_reads_them_with_the_scope(world, path):
    _talk(world)
    address = f"/u/{world['me'].user_name}/{path}?page=true"
    response = _get(world, address)
    assert response.status_code == 401 and 'invalid_token' in response.headers['WWW-Authenticate']
    narrow, _refresh = tokens.issue_token(world['app'], world['me'], 'read:notifications')
    response = _get(world, address, narrow)
    assert response.status_code == 403 and 'insufficient_scope' in response.headers['WWW-Authenticate']
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read')
    assert _get(world, address, theirs).status_code == 403


@pytest.mark.parametrize('path', ['conversations', 'conversations/1'])
def test_a_browser_goes_to_the_websites_chat(world, path):
    response = _get(world, f"/u/{world['me'].user_name}/{path}", accept='text/html')
    assert response.status_code == 302 and '/chat' in response.headers['Location']


def test_secure_mode_lets_only_the_owners_token_through(world):
    assert {'activitypub.user_conversations', 'activitypub.user_conversation'} <= set(BEARER_READ_ENDPOINTS)
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    assert _items(world) == []
    theirs, _refresh = tokens.issue_token(world['app'], world['other'], 'read')
    for token in (theirs, None):
        response = _get(world, f"/u/{world['me'].user_name}/conversations?page=true", token)
        assert response.status_code == 401 and response.headers['WWW-Authenticate'] == 'Signature'


# ------------------------------------------------------------------------------------------------- M8


def _notify(world, message) -> Notification:
    notification = Notification(title='t', url='/x', user_id=world['me'].id, author_id=message.sender_id,
                                notif_type=NOTIF_MESSAGE, subtype='chat_message', read=False,
                                targets={'message_id': message.id})
    db.session.add(notification)
    world['me'].unread_notifications = (world['me'].unread_notifications or 0) + 1
    db.session.commit()
    return notification


def test_a_read_marks_the_conversation_read_up_to_the_message(world):
    conversation, first = _talk(world)
    second = _message(conversation, world['other'], world['me'], 'Later')
    _elsewhere, untouched = _talk(world, 'third')
    noted = [_notify(world, message).id for message in (first, second, untouched)]
    position = f'{_base(world)}/{conversation.id}#{first.id}'
    answer = _ok(_send(world, {'type': 'Read', 'object': position, 'to': [c2s.PUBLIC]}))
    assert (answer['type'], answer['object'], 'to' in answer) == ('Read', position, False)
    db.session.expire_all()
    assert [db.session.get(ChatMessage, row.id).read for row in (first, second, untouched)] == [True, False, False]
    assert [db.session.get(Notification, number).read for number in noted] == [True, False, False]
    assert db.session.get(User, world['me'].id).unread_notifications == 2


def test_a_read_of_no_message_of_the_owners_is_refused(world):
    conversation, message = _talk(world)
    _elsewhere, other = _talk(world, 'third')
    theirs = make_conversation(world['other'], world['third'])
    private = _message(theirs, world['other'], world['third'])
    address = f'{_base(world)}/{conversation.id}'
    for named in (address, f'{address}#', f'{address}#x', f'{address}#{other.id}', f'{address}#{2 ** 31}',
                  f'{_base(world)}/{theirs.id}#{private.id}', f'{_base(world)}/x#{message.id}'):
        _unknown(_send(world, {'type': 'Read', 'object': named}))
    db.session.expire_all()
    assert not any(row.read for row in ChatMessage.query)


# ------------------------------------------------------------------------------------------------- M9


def test_accept_and_ignore_change_the_owners_side_only(world):
    conversation, _ = _talk(world)
    membership.update_member(conversation.id, world['me'].id, state=membership.REQUEST)
    address = f'{_base(world)}/{conversation.id}'
    for _again in range(2):
        answer = _ok(_send(world, {'type': 'Accept', 'object': address, 'to': [c2s.PUBLIC]}))
        assert (answer['type'], answer['object'], 'to' in answer) == ('Accept', address, False)
        assert membership.member(conversation.id, world['me'].id).state == membership.ACTIVE
    _ok(_send(world, {'type': 'Ignore', 'object': address}))
    assert membership.member(conversation.id, world['me'].id).hidden is True
    assert membership.member(conversation.id, world['other'].id).hidden is False
    assert _items(world) == [] and world['tasks'] == []


@pytest.mark.parametrize('kind', ['Accept', 'Ignore'])
def test_neither_takes_anything_else(world, kind):
    theirs = make_conversation(world['other'], world['third'])
    # an Ignore of a person mutes them (C2S stage 27, spec 2026-12-26-c2s-mutes-filters-design F5)
    people = (world['other'].public_url(),) if kind == 'Accept' else ()
    for named in (f'{_base(world)}/{theirs.id}', f'{_base(world)}/', *people, None):
        _unknown(_send(world, {'type': kind, 'object': named}))
    conversation, _ = _talk(world)
    address = f'{_base(world)}/{conversation.id}'
    reader, _refresh = tokens.issue_token(world['app'], world['me'], 'read')
    response = _send(world, {'type': kind, 'object': address}, reader)
    assert response.status_code == 403 and 'insufficient_scope' in response.headers['WWW-Authenticate']
    undo = _send(world, {'type': 'Undo', 'object': {'type': kind, 'object': address}})
    assert (undo.status_code, undo.get_json()) == (422, {'error': 'unsupported activity'})


# ------------------------------------------------------------------------------------------------- M10


def test_the_owners_message_is_deleted_and_its_recipient_told(world):
    conversation, theirs = _talk(world)
    mine = _message(conversation, world['me'], world['other'], 'Oops')
    answer = _ok(_send(world, {'type': 'Delete', 'object': mine.ap_id, 'to': [c2s.PUBLIC]}))
    assert (answer['object'], answer['to']) == (mine.ap_id, [world['other'].public_url()])
    assert world['tasks'] == [('delete_pm', {'message_id': mine.id})]
    db.session.expire_all()
    assert db.session.get(ChatMessage, mine.id).deleted is True
    for named in (mine.ap_id, theirs.ap_id):   # deleted already; another person's
        _unknown(_send(world, {'type': 'Delete', 'object': named}))
    assert db.session.get(ChatMessage, theirs.id).deleted is False


def test_a_message_to_nobody_is_deleted_and_addressed_to_nobody(world):
    conversation, _ = _talk(world)
    mine = _message(conversation, world['me'], world['other'], 'Oops', recipient_id=None)
    assert _ok(_send(world, {'type': 'Delete', 'object': mine.ap_id}))['to'] == []


# --------------------------------------------------------------------------------------- the whole round trip


def test_a_sent_message_is_listed_even_past_a_later_block(world):
    created = _ok(_send(world, {'type': 'Create', 'to': [world['other'].public_url()], 'object': {
        'type': 'Note', 'source': {'content': 'Hi **there**', 'mediaType': 'text/markdown'}}}))
    make_user_block(world['other'], world['me'])
    db.session.commit()
    item, = _items(world)
    assert item['latest']['object']['id'] == created['object']['id']
    assert item['latest']['object']['source']['content'] == 'Hi **there**'
    assert ActivityPubLog.query.filter_by(activity_id=created['id']).count() == 1
