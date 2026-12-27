"""The feedback form in a member's settings (app/user/feedback.py): a bug report, feature request or suggestion goes
to the site's admin as a direct message, and the member is thanked and told no one will ask for their password."""
import pytest
from flask import g

from app import db
from app.models import ChatMessage, Conversation, Notification, User
from tests.factories import make_admin, make_instance, make_user, make_user_block
from tests.test_account_migration import login

pytestmark = pytest.mark.usefixtures('site')

THANKS = ('Thank you for your feedback. Your feedback is a gift. If we need more information, an admin will direct '
          'message you. No one from')


@pytest.fixture
def people(app, db_session):
    """`founder`, user 1 and so an admin; `member`, an ordinary local account."""
    make_instance(app.config['SERVER_NAME'], software='piefed')   # instance 1, which local users name
    founder = make_user(None, 'founder', local=True)
    member = make_user(None, 'member', local=True)
    assert founder.id == 1
    return founder, member


def csrf(app, client):
    """A CSRF token for `client`'s session. generate_csrf keeps its token on `g`, which outlives a request context in
    these tests, so it is dropped first; otherwise a second client in the same test would get the first one's token.
    """
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        g.pop('csrf_token', None)
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def submit(app, user, **data):
    """`user` posts the form. Flask-Login keeps the signed-in user on `g`, which outlives a request in these tests, so
    it is dropped first; otherwise a second person's post would run as the first.
    """
    g.pop('_login_user', None)
    with app.test_client() as client:
        login(client, user)
        form = {'kind': 'bug', 'message': 'The save button does nothing.', 'csrf_token': csrf(app, client)}
        form.update(data)
        response = client.post('/user/settings/feedback', data=form, follow_redirects=True)
        return response.status_code, response.get_data(as_text=True)


def messages_to(user):
    """The direct messages `user` has received, oldest first."""
    return ChatMessage.query.filter_by(recipient_id=user.id).order_by(ChatMessage.id).all()


class TestThePage:
    """The form's page, in both interfaces, and the way to it."""

    def test_it_shows_the_form_and_warns_about_passwords(self, app, people):
        _, member = people
        with app.test_client() as client:
            login(client, member)
            html = client.get('/user/settings/feedback').get_data(as_text=True)
        assert 'id="feedback_form"' in html
        for label in ('Report a bug', 'Request a feature', 'Suggest an improvement', 'Send feedback'):
            assert label in html
        assert 'will ever ask you for it' in html

    def test_the_settings_nav_links_to_it(self, app, people):
        _, member = people
        with app.test_client() as client:
            login(client, member)
            html = client.get('/user/settings/aliases').get_data(as_text=True)
        assert '/user/settings/feedback' in html

    def test_it_shows_in_the_modern_interface_too(self, app, people):
        from tests.test_modern_ui import configure
        _, member = people
        configure(default_ui='modern')
        g.pop('_login_user', None)
        with app.test_client() as client:
            login(client, member)
            response = client.get('/user/settings/feedback')
            settings = client.get('/user/settings').get_data(as_text=True)
        assert response.status_code == 200 and 'id="feedback_form"' in response.get_data(as_text=True)
        assert 'aria-label="Settings pages"' in settings and '/user/settings/feedback' in settings   # modern nav

    def test_it_needs_a_login(self, app, people):
        with app.test_client() as client:
            response = client.get('/user/settings/feedback')
        assert response.status_code == 302 and '/auth/login' in response.headers['Location']


class TestSending:
    """Who gets the message, and what the member is told when nobody can."""

    @pytest.mark.parametrize('kind, heading', [('bug', 'Bug report'), ('feature', 'Feature request'),
                                               ('improvement', 'Suggested improvement')])
    def test_feedback_reaches_the_admin_and_the_member_is_thanked(self, app, people, kind, heading):
        founder, member = people
        status, html = submit(app, member, kind=kind, message='  Dark mode, please.  ')
        assert status == 200
        assert THANKS in html and 'will ever ask you for your password.' in html
        [message] = messages_to(founder)
        assert message.sender_id == member.id
        assert message.body.startswith(f'**Feedback: {heading}**\n\nDark mode, please.\n\n---')
        assert Notification.query.filter_by(user_id=founder.id).count() == 1   # active, not a request

    def test_it_goes_to_the_longest_standing_admin_who_is_not_the_sender(self, app, people):
        founder, member = people
        other = make_admin(make_user(None, 'other_admin', local=True))
        submit(app, founder)   # the founder's own feedback goes to the next admin
        assert len(messages_to(other)) == 1
        submit(app, member)
        assert len(messages_to(founder)) == 1 and len(messages_to(other)) == 1

    def test_an_admin_who_blocked_the_sender_is_passed_over(self, app, people):
        founder, member = people
        other = make_admin(make_user(None, 'other_admin', local=True))
        make_user_block(founder, member)
        submit(app, member)
        assert messages_to(founder) == [] and len(messages_to(other)) == 1

    def test_feedback_every_admin_blocked_is_dropped_but_still_thanked(self, app, people, caplog):
        founder, member = people
        make_user_block(founder, member)
        status, html = submit(app, member)
        assert status == 200 and THANKS in html   # the member is never told they are blocked
        assert ChatMessage.query.count() == 0
        assert 'every admin has blocked them' in caplog.text

    def test_a_site_whose_only_admin_is_the_sender_says_so(self, app, people):
        founder, _ = people
        status, html = submit(app, founder)
        assert status == 200
        assert 'There is no admin to send feedback to.' in html and THANKS not in html
        assert ChatMessage.query.count() == 0

    @pytest.mark.parametrize('field, value', [('can_send_pm', False), ('verified', False)])
    def test_an_account_that_cannot_send_messages_cannot_send_feedback(self, app, people, field, value):
        _, member = people
        setattr(member, field, value)
        db.session.commit()
        status, html = submit(app, member)
        assert status == 200 and 'cannot send feedback' in html and THANKS not in html
        assert ChatMessage.query.count() == 0

    def test_an_existing_conversation_is_reused_and_rejoined(self, app, people):
        founder, member = people
        submit(app, member)
        conversation = Conversation.query.one()
        db.session.execute(db.text('UPDATE conversation_member SET joined = false WHERE conversation_id = :id'),
                           {'id': conversation.id})
        db.session.commit()
        submit(app, member, kind='feature', message='Second thought.')
        assert Conversation.query.count() == 1
        assert len(messages_to(founder)) == 2
        joined = db.session.execute(db.text('SELECT joined FROM conversation_member WHERE conversation_id = :id'),
                                    {'id': conversation.id}).scalars().all()
        assert joined == [True, True]

    @pytest.mark.parametrize('data', [{'message': ''}, {'message': 'x' * 5001}, {'kind': 'complaint'}])
    def test_an_invalid_form_sends_nothing(self, app, people, data):
        _, member = people
        status, html = submit(app, member, **data)
        assert status == 200 and THANKS not in html and 'id="feedback_form"' in html
        assert ChatMessage.query.count() == 0

    def test_a_deleted_founder_is_not_an_admin_to_send_to(self, app, people):
        founder, member = people
        other = make_admin(make_user(None, 'other_admin', local=True))
        db.session.get(User, founder.id).deleted = True
        db.session.commit()
        submit(app, member)
        assert messages_to(founder) == [] and len(messages_to(other)) == 1
