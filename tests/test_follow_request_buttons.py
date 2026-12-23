"""The follow requests page: Accept accepts and Reject rejects (Reject posted to the accept route)."""
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup

import app.user.routes as user_routes
from app import db
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_admin_site_profile import csrf, login

pytestmark = pytest.mark.usefixtures('site')


@pytest.mark.parametrize('button, answer', [('Accept', True), ('Reject', False)])
def test_each_button_gives_its_own_answer(app, db_session, monkeypatch, button, answer):
    member = make_user(make_instance('test.piefed.local', software='piefed'), 'member', local=True, with_keys=True)
    member.verified = True
    asker = make_user(make_instance('far.example'), 'asker')
    db.session.commit()
    answers = []
    monkeypatch.setattr(user_routes.shared_user, 'follow_requests_of', lambda user: [asker])
    monkeypatch.setattr(user_routes.shared_user, 'answer_follow_request',
                        lambda user, requester_id, accept: answers.append((requester_id, accept)))
    forget_login()
    client = app.test_client()
    login(client, member)
    token = csrf(app, client)
    forget_login()
    page = BeautifulSoup(client.get('/user/follow_requests').get_data(as_text=True), 'html.parser')
    pressed = page.find(id=f'request_{asker.id}').find('a', string=button)
    forget_login()
    client.post(urlsplit(pressed['hx-post']).path, data={'csrf_token': token}, headers={'X-CSRFToken': token})
    assert answers == [(asker.id, answer)]
