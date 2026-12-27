"""Blocking people and reporting through the C2S API: the owner's list of the people they block, and what the outbox
does with a Block, its Undo and a Flag.
"""
import json

import pytest

import app.activitypub.routes as ap_routes
import app.chat.util as chat_util
import app.shared.post as shared_post
import app.shared.reply as shared_reply
import app.shared.user as shared_user
from app import db
from app.constants import REPORT_TYPE_COMMUNITY, REPORT_TYPE_MESSAGE, REPORT_TYPE_POST, REPORT_TYPE_REPLY, \
    REPORT_TYPE_USER
from app.models import ActivityPubLog, ChatMessage, Notification, Report, Site, UserBlock
from app.oauth_server import tokens
from tests.factories import admin_role, grant_role, make_community, make_conversation, make_instance, make_post, \
    make_post_reply, make_user, make_user_block

AS = 'application/activity+json'
ALL = 'read:blocks write:blocks write:reports'


@pytest.fixture
def world(app, api_baseline, monkeypatch):
    """Three local people, an admin, a remote person and a community, with a token for `me`. `tasks` records the tasks
    that would tell other servers.
    """
    tasks = []
    for module in (chat_util, shared_post, shared_reply, shared_user):
        monkeypatch.setattr(module, 'task_selector', lambda name, **kwargs: tasks.append((name, kwargs)))
    registered, _secret = tokens.register_app('MyClient', ['https://app.example/cb'], 'read write follow', None)
    people = {name: make_user(None, f'br{name}', local=True, with_keys=True) for name in ('me', 'other', 'third')}
    admin = make_user(None, 'bradmin', local=True)
    grant_role(admin, admin_role())
    for person in (*people.values(), admin):
        person.ap_profile_id = f'https://test.piefed.local/u/{person.user_name}'
    far = make_user(make_instance('peer.example'), 'brfar')
    community = make_community('reportable')
    db.session.commit()
    access, _refresh = tokens.issue_token(registered, people['me'], ALL)
    return {**people, 'admin': admin, 'far': far, 'community': community, 'app': registered, 'token': access,
            'client': app.test_client(), 'tasks': tasks}


def _get(world, path, token=None, accept=AS):
    headers = {'Accept': accept}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return world['client'].get(path, headers=headers)


def _base(world) -> str:
    return f"{world['me'].public_url()}/blocked"


def _read(world, address=None) -> dict:
    """GET a document as the owner, checking that it is served as private."""
    response = _get(world, (address or _base(world)).replace('https://test.piefed.local', ''), world['token'])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.mimetype == AS and response.headers['Cache-Control'] == 'private, no-store'
    return response.get_json()


def _listed(world) -> list[str]:
    """The people on the owner's list, by id."""
    return [item['id'] for item in _read(world, f'{_base(world)}?page=true')['orderedItems']]


def _send(world, body, token=None):
    """POST an activity to the owner's outbox."""
    return world['client'].post(f"/u/{world['me'].user_name}/outbox", data=json.dumps(body), content_type=AS,
                                headers={'Authorization': f"Bearer {token or world['token']}"})


def _ok(response) -> dict:
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _refused(response, status, error):
    assert (response.status_code, response.get_json()) == (status, {'error': error})


def _flag(world, named, summary='Spam', **more):
    """Report `named`, with the reasons in `summary`."""
    return _send(world, {'type': 'Flag', 'object': named, 'summary': summary, **more})


def _blocks(world) -> list[int]:
    return [row.blocked_id for row in UserBlock.query.filter_by(blocker_id=world['me'].id)]


def test_the_person_names_the_list_under_the_feps_term(world):
    document = _get(world, f"/u/{world['me'].user_name}").get_json()
    assert document['blocked'] == _base(world) and _base(world) not in document['streams']
    terms = next(part for part in document['@context'] if isinstance(part, dict) and 'c2s' in part)
    assert terms['blocked'] == {'@id': 'https://purl.archive.org/socialweb/blocked#blocked', '@type': '@id'}


def test_secure_modes_minimal_document_names_it_and_the_owner_reads_it(world):
    db.session.get(Site, 1).require_signed_fetch = True
    db.session.commit()
    assert _get(world, f"/u/{world['me'].user_name}").get_json()['blocked'] == _base(world)
    assert _read(world)['type'] == 'OrderedCollection'


def test_the_list_holds_the_people_blocked_latest_first_in_pages(world, monkeypatch):
    monkeypatch.setattr(ap_routes, 'OUTBOX_PAGE_SIZE', 1)
    assert _read(world)['first'] == f'{_base(world)}?page=true'
    assert _read(world, f'{_base(world)}?page=true')['orderedItems'] == []
    first = make_user_block(world['me'], world['other'])
    second = make_user_block(world['me'], world['far'])
    make_user_block(world['third'], world['me'])  # someone else's block of the owner is never shown to them
    page = _read(world, f'{_base(world)}?page=true')
    [item] = page['orderedItems']
    assert (item['id'], item['type'], item['preferredUsername']) == (world['far'].public_url(), 'Person', 'brfar')
    assert page['next'] == f'{_base(world)}?page=true&max_id={second.id}'
    page = _read(world, page['next'])
    assert [person['id'] for person in page['orderedItems']] == [world['other'].public_url()]
    assert page['id'] == f'{_base(world)}?page=true&max_id={second.id}' and 'next' not in page
    assert _read(world, f'{_base(world)}?page=true&max_id={first.id}')['orderedItems'] == []


def test_a_banned_person_stays_listed_and_a_deleted_one_does_not(world):
    """A banned person is still blocked, so the owner must be able to see and undo it."""
    make_user_block(world['me'], world['other'])
    make_user_block(world['me'], world['third'])
    world['other'].banned, world['third'].deleted = True, True
    db.session.commit()
    assert _listed(world) == [world['other'].public_url()]


def test_only_the_owner_reads_it_with_the_scope(world):
    path = f"/u/{world['me'].user_name}/blocked"
    narrow, _ = tokens.issue_token(world['app'], world['me'], 'read:statuses')
    other, _ = tokens.issue_token(world['app'], world['other'], ALL)
    assert _get(world, path).status_code == _get(world, path, 'nonsense').status_code == 401
    assert _get(world, path, narrow).status_code == _get(world, path, other).status_code == 403


def test_a_browser_goes_to_the_websites_settings(world):
    response = _get(world, f"/u/{world['me'].user_name}/blocked", accept='text/html')
    assert response.status_code == 302 and response.headers['Location'].endswith('/user/settings/filters')


def test_a_block_blocks_the_person_once_and_tells_nobody(world):
    """Even when the client addresses the Block, nobody is told and the logged activity names no recipient."""
    named = world['other'].public_url()
    answer = _ok(_send(world, {'type': 'Block', 'object': named, 'to': [named]}))
    _ok(_send(world, {'type': 'Block', 'object': {'type': 'Person', 'id': named}}))
    assert _blocks(world) == [world['other'].id] and _listed(world) == [named]
    assert (answer['type'], answer['object']) == ('Block', named) and 'to' not in answer
    logged = ActivityPubLog.query.filter_by(activity_id=answer['id']).one()
    assert 'to' not in json.loads(logged.activity_json) and world['tasks'] == []
    assert _get(world, answer['id'].replace('https://test.piefed.local', '')).status_code in (403, 404)


def test_who_cannot_be_blocked(world):
    _refused(_send(world, {'type': 'Block', 'object': world['admin'].public_url()}), 403,
             'You cannot block admin or staff')
    for named in (world['me'].public_url(), 'https://peer.example/u/nobody', None):
        _refused(_send(world, {'type': 'Block', 'object': named}), 422, 'unknown object')
    assert _blocks(world) == []


def test_a_fault_while_blocking_is_not_called_a_refusal(world, monkeypatch):
    """An exception that is not a deliberate refusal must not be passed on as one."""
    def broken(*_args):
        raise RuntimeError('a fault')
    monkeypatch.setattr(shared_user, 'block_another_user', broken)
    _refused(_send(world, {'type': 'Block', 'object': world['other'].public_url()}), 500, 'Something went wrong')


def test_an_undo_unblocks_by_the_blocks_id_or_embedded(world):
    named = world['other'].public_url()
    block = _ok(_send(world, {'type': 'Block', 'object': named}))
    answer = _ok(_send(world, {'type': 'Undo', 'object': block['id']}))
    assert _blocks(world) == [] and answer['object']['type'] == 'Block' and 'to' not in answer
    make_user_block(world['me'], world['other'])
    world['other'].banned = True  # still theirs to unblock
    db.session.commit()
    _ok(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': named}}))
    assert _blocks(world) == []


@pytest.mark.parametrize('named', ['other', None])
def test_an_undo_of_no_block_is_refused(world, named):
    named = world[named].public_url() if named else None
    _refused(_send(world, {'type': 'Undo', 'object': {'type': 'Block', 'object': named}}), 422, 'unknown object')


@pytest.mark.parametrize('body', [{'type': 'Block'}, {'type': 'Undo', 'object': {'type': 'Block'}}, {'type': 'Flag'}])
def test_each_needs_its_scope(world, body):
    narrow, _ = tokens.issue_token(world['app'], world['me'], 'write:statuses write:follows')
    response = _send(world, body, narrow)
    assert response.status_code == 403 and 'insufficient_scope' in response.headers['WWW-Authenticate']


def _post(world, author='other'):
    post = make_post(world['community'], world[author], ap_id='https://test.piefed.local/post/br1')
    db.session.commit()
    return post


def test_a_post_and_a_comment_are_reported_as_the_website_does(world):
    post = _post(world)
    reply = make_post_reply(post, world['other'])
    reply.ap_id = 'https://test.piefed.local/comment/br1'
    db.session.commit()
    answer = _ok(_flag(world, post.ap_id, 'Spam, Harassment', content='<p>See &amp; act</p>', to=['https://x.example/']))
    _ok(_flag(world, reply.ap_id))
    on_post, on_reply = Report.query.order_by(Report.id).all()
    assert (on_post.type, on_post.suspect_post_id, on_post.reasons, on_post.description) == \
        (REPORT_TYPE_POST, post.id, 'Spam, Harassment', 'See & act')
    assert (on_reply.type, on_reply.suspect_post_reply_id, on_reply.description) == (REPORT_TYPE_REPLY, reply.id, '')
    assert {on_post.reporter_id, on_reply.reporter_id} == {world['me'].id}
    assert (answer['type'], answer['object']) == ('Flag', post.ap_id) and not {'to', 'summary', 'content'} & set(answer)
    assert _get(world, answer['id'].replace('https://test.piefed.local', '')).status_code in (403, 404)


def test_a_comment_reported_for_minor_abuse_alerts_the_administrators(world):
    """The website alerts the administrators for this reason, so a report from an app must too."""
    reply = make_post_reply(_post(world), world['other'])
    reply.ap_id = 'https://test.piefed.local/comment/br2'
    db.session.commit()
    _ok(_flag(world, reply.ap_id, 'Spam'))
    assert Notification.query.filter_by(user_id=world['admin'].id).count() == 0
    _ok(_flag(world, reply.ap_id, 'Minor abuse or sexualization'))
    assert Notification.query.filter_by(user_id=world['admin'].id).count() == 1


def test_a_post_the_owner_may_not_read_is_unknown(world):
    post = _post(world)
    post.deleted = True
    db.session.commit()
    _refused(_flag(world, post.ap_id), 422, 'unknown object')


def test_a_remote_authors_server_is_told_only_when_addressed(world):
    """The reporter chooses whether the author's server hears of it, by addressing the author."""
    post = _post(world, 'far')
    _ok(_flag(world, post.ap_id))
    assert world['tasks'] == []
    _ok(_flag(world, post.ap_id, content='Look', to=[world['far'].public_url()]))
    [(name, sent)] = world['tasks']
    assert name == 'report_post' and sent['instance_ids'] == [world['far'].instance_id]
    assert sent['summary'] == 'Spam - Look'


def test_a_person_is_reported_and_their_server_told_when_addressed(world):
    far = world['far'].public_url()
    _ok(_flag(world, far))
    assert world['tasks'] == []
    _ok(_flag(world, far, to=[far]))
    _ok(_flag(world, far, content='A note', to=far))
    _ok(_flag(world, world['other'].public_url(), to=[world['other'].public_url()]))
    assert [report.type for report in Report.query.all()] == [REPORT_TYPE_USER] * 4
    assert world['tasks'] == [('report_person', {'user_id': world['me'].id, 'reported_id': world['far'].id,
                                                 'summary': summary}) for summary in ('Spam', 'Spam - A note')]


def test_an_assessed_person_is_answered_the_same_and_not_reported(world):
    """An admin who has already assessed the person set `reports` to -1. The reporter is not told that."""
    world['other'].reports = -1
    db.session.commit()
    _ok(_flag(world, world['other'].public_url()))
    assert Report.query.count() == 0


def test_a_community_is_reported_and_nobody_elsewhere_told(world):
    named = world['community'].public_url()
    _ok(_flag(world, named, content='The whole of it', to=[named]))
    report = Report.query.one()
    assert (report.type, report.suspect_community_id, report.description) == \
        (REPORT_TYPE_COMMUNITY, world['community'].id, 'The whole of it')
    assert world['tasks'] == []


def test_a_conversation_is_reported_with_the_others_messages_for_their_server(world):
    """Only the messages the other person sent go to their server."""
    conversation = make_conversation(world['far'], world['me'])
    for number, (sender, to) in enumerate([('far', 'me'), ('me', 'far')]):
        db.session.add(ChatMessage(sender_id=world[sender].id, recipient_id=world[to].id, body='Hi', body_html='Hi',
                                   conversation_id=conversation.id, ap_id=f'https://peer.example/m/{number}'))
    db.session.commit()
    address = f"{world['me'].public_url()}/conversations/{conversation.id}"
    _ok(_flag(world, address))
    assert world['tasks'] == []
    _ok(_flag(world, address, content='Rude', to=[world['far'].public_url()]))
    assert [(report.type, report.suspect_conversation_id) for report in Report.query.all()] == \
        [(REPORT_TYPE_MESSAGE, conversation.id)] * 2
    assert world['tasks'] == [('report_chat', {'user_id': world['me'].id, 'reported_id': world['far'].id,
                                               'message_ap_ids': ['https://peer.example/m/0'],
                                               'summary': 'Spam - Rude'})]
    assert Notification.query.filter_by(user_id=world['admin'].id).count() == 2


def test_someone_elses_conversation_is_unknown(world):
    conversation = make_conversation(world['other'], world['third'])
    _refused(_flag(world, f"{world['me'].public_url()}/conversations/{conversation.id}"), 422, 'unknown object')
    assert Report.query.count() == 0


@pytest.mark.parametrize('named', ['https://peer.example/nothing', None, ['https://peer.example/a'], 'me'])
def test_nothing_else_is_reported(world, named):
    _refused(_flag(world, world['me'].public_url() if named == 'me' else named), 422, 'unknown object')
    assert Report.query.count() == 0


def test_the_reasons_are_required_and_cut_and_the_note_is_limited(world):
    named = world['other'].public_url()
    for reasons in ('', '<p> </p>', None, ['Spam']):
        _refused(_flag(world, named, reasons), 422, 'Say why in summary')
    _refused(_flag(world, named, content='n' * 256), 422, 'The note is over 255 characters')
    assert Report.query.count() == 0
    _ok(_flag(world, named, 'r' * 300, content='n' * 255))
    report = Report.query.one()
    assert (len(report.reasons), len(report.description)) == (255, 255)
