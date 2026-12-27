"""One gate in front of the routes that name an account, community, feed, post or reply.

Off the onion, a route whose arguments name an onion row answers as a route naming a row nobody holds, with the same
status and the same body, so the answer does not tell that the row exists. The gate is one table of argument names
(app/hidden_routes.py), which tests/test_hidden_routes_table.py checks against the URL map.
"""
import pytest
from sqlalchemy.exc import NoResultFound

from app import db
from app.hidden_routes import _value_hidden, hidden_notifications
from app.local_only import found_here, hidden_message_clause, one_here
from app.models import ChatMessage, Conversation, utcnow
from tests.test_instance_visible_here import get
from tests.test_onion_hidden_on_clearnet import api
from tests.test_per_domain_ap_routes import onion_proxy
from tests.test_per_domain_html_routes import Visitor
from tests.two_domains import FIRST, ONION, primary_request, onion_request
from tests.conftest import forget_login

pytestmark = pytest.mark.usefixtures('site')

NOBODY = 2 ** 30   # an id no row holds


def answer(response):
    return response.status_code, response.headers.get('Location'), response.get_data()


def visit(app, user, method, path, host=FIRST):
    forget_login()
    visitor = Visitor(app, user, host)
    return visitor.post(path) if method == 'POST' else visitor.get(path)


def assert_same(app, user, method, hidden, missing, host=FIRST):
    found, absent = visit(app, user, method, hidden, host), visit(app, user, method, missing, host)
    assert answer(found) == answer(absent), (hidden, answer(found)[:2], answer(absent)[:2])
    assert found.status_code == 404, hidden


def moderator_routes(onion, user_id):
    community = onion.first_art.id
    return [('GET', f'/community/community/{community}/{user_id}/ban_user_community'),
            ('POST', f'/community/community/{community}/{user_id}/ban_user_community'),
            ('POST', f'/community/community/{community}/{user_id}/unban_user_community'),
            ('POST', f'/community/community/{community}/{user_id}/kick_user_community'),
            ('POST', f'/community/community/{community}/make_owner/{user_id}'),
            ('POST', f'/community/community/{community}/remove_owner/{user_id}'),
            ('POST', f'/community/community/{community}/moderators/add/{user_id}'),
            ('POST', f'/community/community/{community}/moderators/remove/{user_id}'),
            ('GET', f'/chat/ban_from_mod/{user_id}/{community}')]


def test_a_moderators_routes_answer_an_onion_account_as_an_id_nobody_holds(app, onion_hidden_on_clearnet_onion):
    for (method, hidden), (_, missing) in zip(moderator_routes(onion_hidden_on_clearnet_onion, onion_hidden_on_clearnet_onion.onion_bob.id),
                                              moderator_routes(onion_hidden_on_clearnet_onion, NOBODY)):
        assert_same(app, onion_hidden_on_clearnet_onion.admin, method, hidden, missing)
    assert db.session.get(type(onion_hidden_on_clearnet_onion.onion_bob), onion_hidden_on_clearnet_onion.onion_bob.id).id == onion_hidden_on_clearnet_onion.onion_bob.id   # nothing was done


def test_on_the_onion_the_ban_page_names_its_account(app, onion_hidden_on_clearnet_onion):
    response = visit(app, onion_hidden_on_clearnet_onion.admin, 'GET', f'/community/community/{onion_hidden_on_clearnet_onion.onion_art.id}/{onion_hidden_on_clearnet_onion.onion_bob.id}'
                                              f'/ban_user_community', host=ONION)
    assert response.status_code == 200


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_a_new_message_to_an_onion_account_answers_as_one_to_an_id_nobody_holds(app, onion_hidden_on_clearnet_onion, method):
    assert_same(app, onion_hidden_on_clearnet_onion.admin, method, f'/chat/{onion_hidden_on_clearnet_onion.onion_bob.id}/new', f'/chat/{NOBODY}/new')


def test_on_the_onion_a_new_message_to_it_is_offered(app, onion_hidden_on_clearnet_onion):
    assert visit(app, onion_hidden_on_clearnet_onion.admin, 'GET', f'/chat/{onion_hidden_on_clearnet_onion.onion_bob.id}/new', host=ONION).status_code == 200


@pytest.mark.parametrize('signed_in', [False, True])
@pytest.mark.parametrize('hidden, missing', [
    (f'/community/lookup/art/{ONION}', f'/community/lookup/nope/{ONION}'),
    (f'/user/lookup/bob/{ONION}', f'/user/lookup/nobody/{ONION}'),
    (f'/community/lookup/art/www.{ONION}', f'/community/lookup/nope/www.{ONION}'),
    (f'/c/art@{ONION}', f'/c/nope@{ONION}'),
    (f'/u/bob@{ONION}', f'/u/nobody@{ONION}'),
    (f'/community/art@{ONION}/moderate', f'/community/nope@{ONION}/moderate'),
])
def test_a_lookup_of_an_onion_name_answers_as_one_of_a_name_nobody_holds(app, onion_hidden_on_clearnet_onion, signed_in, hidden, missing):
    if signed_in:
        assert_same(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', hidden, missing)
    else:
        found, absent = get(app, hidden), get(app, missing)
        assert answer(found) == answer(absent), hidden
        assert found.status_code == 404, hidden


def test_on_the_onion_its_lookups_still_redirect(app, onion_hidden_on_clearnet_onion):
    response = visit(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', f'/community/lookup/art/{ONION}', host=ONION)
    assert response.status_code == 302 and response.headers['Location'].endswith('/c/art')
    response = visit(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', f'/user/lookup/bob/{ONION}', host=ONION)
    assert response.status_code == 302 and response.headers['Location'].endswith('/u/bob')


def test_subscribing_to_an_onion_account_answers_as_for_an_id_nobody_holds(app, onion_hidden_on_clearnet_onion):
    assert_same(app, onion_hidden_on_clearnet_onion.first_bob, 'POST', f'/user/{onion_hidden_on_clearnet_onion.onion_bob.id}/notification',
                f'/user/{NOBODY}/notification')
    assert not onion_hidden_on_clearnet_onion.onion_bob.notify_new_posts(onion_hidden_on_clearnet_onion.first_bob.id)


@pytest.mark.parametrize('sub', ['', '/report', '/block', '/upvotes'])
def test_an_onion_accounts_alternate_name_answers_as_a_name_nobody_holds(app, onion_hidden_on_clearnet_onion, sub):
    onion_hidden_on_clearnet_onion.onion_bob.alt_user_name = 'quietotter'
    db.session.commit()
    method = 'POST' if sub == '/block' else 'GET'
    assert_same(app, onion_hidden_on_clearnet_onion.first_bob, method, f'/u/quietotter{sub}', f'/u/loudbadger{sub}')


@pytest.mark.parametrize('path', ['/u/%00', '/u/%00/upvotes', '/u/bob%00@x/report', '/c/%00', '/community/%00/moderate',
                                  '/community/%00/feed', f'/community/lookup/%00/{ONION}', '/community/lookup/art/%00',
                                  '/user/lookup/%00/x', '/user/lookup/bob/a%00b', '/u/bob@[::/upvotes',
                                  '/community/lookup/art/[::', '/c/a@b@c'])
@pytest.mark.parametrize('signed_in', [False, True])
def test_junk_in_an_object_argument_is_not_a_server_error(app, onion_hidden_on_clearnet_onion, path, signed_in):
    response = visit(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', path) if signed_in else get(app, path)
    assert response.status_code in (302, 400, 404), (path, response.status_code)


def test_the_chat_lists_no_conversation_with_an_onion_account_on_the_default_domain(app, talking, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the reply form renders its token
    response = visit(app, talking.first_bob, 'GET', '/chat')
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/chat/{talking.with_admin.id}')
    body = visit(app, talking.first_bob, 'GET', f'/chat/{talking.with_admin.id}').get_data(as_text=True)
    assert 'FIRSTCHAT' in body and 'ONIONCHAT' not in body and ONION not in body
    assert f'/chat/{talking.with_onion.id}' not in body
    assert_same(app, talking.first_bob, 'GET', f'/chat/{talking.with_onion.id}', f'/chat/{NOBODY}')


def test_the_apis_messages_leave_out_a_conversation_with_an_onion_account_on_the_default_domain(app, talking,
                                                                                             monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    body = api(app, '/api/alpha/private_message/list', talking.first_bob).get_data(as_text=True)
    assert 'FIRSTCHAT' in body and 'ONIONCHAT' not in body
    found = api(app, f'/api/alpha/private_message/conversation?conversation_id={talking.with_onion.id}',
                talking.first_bob)
    absent = api(app, f'/api/alpha/private_message/conversation?conversation_id={NOBODY}', talking.first_bob)
    assert (found.status_code, found.get_data()) == (absent.status_code, absent.get_data())
    found = api(app, f'/api/alpha/private_message/conversation?person_id={talking.onion_bob.id}', talking.first_bob)
    assert 'ONIONCHAT' not in found.get_data(as_text=True)


def test_on_the_onion_the_conversation_is_listed(app, talking, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the reply form renders its token
    body = visit(app, talking.first_bob, 'GET', f'/chat/{talking.with_onion.id}', host=ONION).get_data(as_text=True)
    assert 'ONIONCHAT' in body


def test_the_api_sends_no_message_to_an_onion_account_on_the_default_domain(app, talking, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    answers = []
    for recipient in (talking.onion_bob.id, NOBODY):
        forget_login()
        answers.append(app.test_client().post('/api/alpha/private_message', base_url=f'https://{FIRST}',
                                              json={'recipient_id': recipient, 'content': 'hello'},
                                              headers={'Authorization': f'Bearer {talking.first_bob.encode_jwt_token()}'}))
    assert (answers[0].status_code, answers[0].get_data()) == (answers[1].status_code, answers[1].get_data())
    assert ChatMessage.query.filter_by(recipient_id=talking.onion_bob.id).count() == 0


def test_the_apis_subscribe_answers_an_onion_account_as_an_id_nobody_holds(app, onion_hidden_on_clearnet_onion, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    answers = []
    for person in (onion_hidden_on_clearnet_onion.onion_bob.id, NOBODY):
        forget_login()
        answers.append(app.test_client().put('/api/alpha/user/subscribe', base_url=f'https://{FIRST}',
                                             json={'person_id': person, 'subscribe': True},
                                             headers={'Authorization': f'Bearer {onion_hidden_on_clearnet_onion.first_bob.encode_jwt_token()}'}))
    assert (answers[0].status_code, answers[0].get_data()) == (answers[1].status_code, answers[1].get_data())
    assert not onion_hidden_on_clearnet_onion.onion_bob.notify_new_posts(onion_hidden_on_clearnet_onion.first_bob.id)


@pytest.mark.parametrize('spelling', ['QuietOtter', 'QUIETOTTER', 'quietotter%20', '%20quietotter', 'quietotter%09'])
@pytest.mark.parametrize('sub', ['', '/report', '/upvotes'])
def test_an_alternate_name_in_any_case_or_spacing_answers_as_a_name_nobody_holds(app, onion_hidden_on_clearnet_onion, spelling, sub):
    onion_hidden_on_clearnet_onion.onion_bob.alt_user_name = 'quietotter'
    db.session.commit()
    assert_same(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', f'/u/{spelling}{sub}', f'/u/loudbadger{sub}')


@pytest.mark.parametrize('hidden, missing', [
    (f'/u/BOB@{ONION.upper()}', f'/u/NOBODY@{ONION.upper()}'),
    (f'/u/bob@{ONION}%20', f'/u/nobody@{ONION}%20'),
    (f'/u/%20bob@{ONION}', f'/u/%20nobody@{ONION}'),
    (f'/c/ART@{ONION.upper()}', f'/c/NOPE@{ONION.upper()}'),
    (f'/c/art@{ONION}%20', f'/c/nope@{ONION}%20'),
    (f'/community/Art@{ONION}./moderate', f'/community/nope@{ONION}./moderate'),
    (f'/user/lookup/BOB/{ONION.upper()}', f'/user/lookup/NOBODY/{ONION.upper()}'),
    (f'/user/lookup/bob/{ONION}%20', f'/user/lookup/nobody/{ONION}%20'),
    (f'/community/lookup/art/{ONION.upper()}:80', f'/community/lookup/nope/{ONION.upper()}:80'),
    (f'/feed/lookup/news/{ONION.upper()}', f'/feed/lookup/nothing/{ONION.upper()}'),
])
def test_a_name_on_the_onion_in_any_case_or_spacing_answers_as_a_name_nobody_holds(app, onion_hidden_on_clearnet_onion, hidden, missing):
    assert_same(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', hidden, missing)


@pytest.mark.parametrize('path', ['/f/%00/submit', '/topic/%00/submit', '/tag/%00', '/f/a%00b', '/topic/a%00b',
                                  '/feed/lookup/%00/x'])
@pytest.mark.parametrize('signed_in', [False, True])
def test_a_nul_in_any_string_argument_is_not_a_server_error(app, onion_hidden_on_clearnet_onion, path, signed_in):
    response = visit(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', path) if signed_in else get(app, path)
    assert response.status_code in (302, 400, 404), (path, response.status_code)


def test_an_accounts_own_name_wins_over_an_onion_accounts_alternate_name(app, onion_hidden_on_clearnet_onion):
    onion_hidden_on_clearnet_onion.onion_bob.alt_user_name = 'bob'   # the primary domain's bob's own name
    db.session.commit()
    response = visit(app, onion_hidden_on_clearnet_onion.first_bob, 'GET', '/u/bob')
    assert response.status_code == 200 and ONION not in response.get_data(as_text=True)


def test_a_message_goes_with_its_conversation_for_the_gate_the_finder_and_the_batch(app, talking):
    """In a group conversation with an onion member, a message between two clearnet accounts is hidden by all three."""
    group = Conversation(user_id=talking.first_bob.id)
    group.members.extend([talking.first_bob, talking.admin, talking.onion_bob])
    db.session.add(group)
    db.session.commit()
    message = ChatMessage(conversation_id=group.id, sender_id=talking.admin.id, recipient_id=talking.first_bob.id,
                          body='GROUP', body_html='<p>GROUP</p>')
    db.session.add(message)
    db.session.commit()
    rule = '/private_message/<int:message_id>'
    notice = type('Notice', (), {'url': f'/private_message/{message.id}', 'targets': {}, 'author_id': None})()
    with primary_request(app):
        assert (_value_hidden('message_id', message.id, rule), found_here(ChatMessage, message.id),
                hidden_notifications([notice])) == (True, None, [True])
    with onion_request(app):
        assert not _value_hidden('message_id', message.id, rule)


def test_a_message_whose_conversation_cannot_be_read_is_hidden_wherever_anything_is(app, talking):
    """A message with no conversation (a legacy row) fails closed, as a reply whose ancestry cannot be read does."""
    message = ChatMessage(conversation_id=None, sender_id=talking.admin.id, recipient_id=talking.first_bob.id,
                          body='LEGACY', body_html='<p>LEGACY</p>')
    db.session.add(message)
    db.session.commit()
    rule = '/private_message/<int:message_id>'
    notice = type('Notice', (), {'url': f'/private_message/{message.id}', 'targets': {}, 'author_id': None})()
    with primary_request(app):
        assert (_value_hidden('message_id', message.id, rule), found_here(ChatMessage, message.id),
                hidden_notifications([notice])) == (True, None, [True])
        with pytest.raises(NoResultFound):
            one_here(ChatMessage.query.filter_by(id=message.id), ChatMessage)
        assert ChatMessage.query.filter_by(id=message.id).filter(hidden_message_clause()).count() == 1
    with onion_request(app):   # nothing is hidden on the onion
        assert found_here(ChatMessage, message.id) is not None


def test_the_reaction_picker_of_a_visible_post_or_reply_answers_where_anything_is_hidden(app, onion_hidden_on_clearnet_onion):
    """Each URL must name its own kind of row: a post's id under the argument name `comment_id` would be looked up as a
    reply.
    """
    from tests.factories import make_post_reply
    world = onion_hidden_on_clearnet_onion
    world.first_bob.verified, world.first_bob.private_key = True, 'a key'
    reply = make_post_reply(world.first_post, world.first_bob)
    db.session.commit()
    assert visit(app, world.first_bob, 'GET', f'/post/{world.first_post.id}/emoji_list').status_code == 200
    assert visit(app, world.first_bob, 'GET', f'/comment/{reply.id}/emoji_list').status_code == 200
    assert_same(app, world.first_bob, 'GET', f'/post/{world.post.id}/emoji_list', f'/post/{NOBODY}/emoji_list')
    assert_same(app, world.first_bob, 'GET', f'/comment/{world.reply.id}/emoji_list', f'/comment/{NOBODY}/emoji_list')
