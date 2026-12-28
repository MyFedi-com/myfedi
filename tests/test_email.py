"""app/email.py: what the account, approval, topic suggestion and other mails it writes say, which of the two paths it
takes (an SMTP server or Amazon SES, decided by which config key is set), and the small SMTP class.

Nothing here talks to a real server. `smtplib` and `boto3.client`, or the function above them, are patched, and
what is asserted is the call that would have been made and the message it carries.
"""
import re
import ssl
from datetime import datetime
from email import message_from_bytes
from email import policy as email_policy
from email.errors import HeaderParseError
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from flask import current_app, g

from app import db
from app.email import (SMTPEmailService, from_header, send_async_email, send_email,
                       send_password_reset_email, send_prepaid_reminder,
                       send_registration_approved_email,
                       send_topic_suggestion, send_verification_email)
from app.models import Site
from tests.factories import make_community


@pytest.fixture
def env(app, api_baseline):
    """A named instance with a contact address, and a user to write to."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.name = 'Probeland'
    g.site.contact_email = 'admin@probeland.test'
    db.session.commit()
    return SimpleNamespace(app=app, user=api_baseline.user2,
                           baseline=api_baseline)


@pytest.fixture
def smtp(monkeypatch):
    """An instance configured to send through an SMTP server."""
    for key, value in (('MAIL_SERVER', 'mail.probeland.test'),
                       ('MAIL_PORT', 587), ('MAIL_USERNAME', 'postmaster'),
                       ('MAIL_PASSWORD', 'secret'), ('MAIL_USE_TLS', True),
                       ('MAIL_FROM', 'noreply@probeland.test'),
                       ('AWS_REGION', None),
                       ('BOUNCE_ADDRESS', 'bounces@probeland.test')):
        monkeypatch.setitem(current_app.config, key, value)


@pytest.fixture
def ses(monkeypatch):
    """An instance configured to send through Amazon SES instead."""
    for key, value in (('MAIL_SERVER', None), ('AWS_REGION', 'eu-west-1'),
                       ('MAIL_FROM', 'noreply@probeland.test'),
                       ('BOUNCE_ADDRESS', 'bounces@probeland.test')):
        monkeypatch.setitem(current_app.config, key, value)


def assert_verifying(context):
    """The TLS context checks both the certificate and the host name."""
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def a_service(use_tls=True):
    """An SMTPEmailService over mocks; `constructors` holds the plain and the SSL one, to see which was opened."""
    with patch('smtplib.SMTP') as plain, patch('smtplib.SMTP_SSL') as secure:
        service = SMTPEmailService('postmaster', 'secret',
                                   ('mail.probeland.test', 587),
                                   use_tls=use_tls)
    service.constructors = (plain, secure)
    return service


class TestWhereAMessageIsHandedOff:
    """A message is sent in the process in debug, and queued otherwise."""
    def test_in_debug_it_is_sent_here_and_now(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DEBUG', True)
        with patch('app.email.send_async_email') as task:
            send_email('a subject', 'a@b.test', ['c@d.test'], 'text', '<p>x</p>')
        task.assert_called_once_with('a subject', 'a@b.test', ['c@d.test'],
                                     'text', '<p>x</p>', None, None)

    def test_otherwise_it_is_queued(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DEBUG', False)
        with patch('app.email.send_async_email') as task:
            send_email('a subject', 'a@b.test', ['c@d.test'], 'text',
                       '<p>x</p>', reply_to='e@f.test')
        task.delay.assert_called_once_with('a subject', 'a@b.test',
                                           ['c@d.test'], 'text', '<p>x</p>',
                                           'e@f.test', None)

    def test_an_unsubscribe_link_goes_with_it(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DEBUG', False)
        with patch('app.email.send_async_email') as task:
            send_email('a subject', 'a@b.test', ['c@d.test'], 'text', '<p>x</p>',
                       list_unsubscribe='https://probeland.test/unsub/1/tok')
        assert task.delay.call_args.args[-1] == 'https://probeland.test/unsub/1/tok'


class TestSendingThroughAnSmtpServer:
    """send_async_email with an SMTP server set."""
    def sent(self, **kwargs):
        """Send one message and return the mocked SMTPEmailService class."""
        with patch('app.email.SMTPEmailService') as service:
            send_async_email(kwargs.pop('subject', 'a subject'),
                             kwargs.pop('sender', 'Probeland <a@b.test>'),
                             kwargs.pop('recipients', ['c@d.test']),
                             'text', '<p>x</p>',
                             kwargs.pop('reply_to', None),
                             kwargs.pop('list_unsubscribe', None))
        return service

    def test_an_unsubscribe_link_when_one_is_given(self, env, smtp):
        service = self.sent(list_unsubscribe='https://probeland.test/unsub/1/tok')
        service.return_value.set_list_unsubscribe.assert_called_once_with('https://probeland.test/unsub/1/tok')

    def test_and_none_without_one(self, env, smtp):
        assert self.sent().return_value.set_list_unsubscribe.call_count == 0

    def test_a_task_queued_before_the_link_existed_still_runs(self, env, smtp):
        """Celery may hold messages queued with six arguments across a deploy."""
        with patch('app.email.SMTPEmailService') as service:
            send_async_email('a subject', 'a@b.test', ['c@d.test'], 'text', '<p>x</p>', None)
        service.return_value.send_all.assert_called_once()

    def test_the_server_it_is_told_to_use(self, env, smtp):
        service = self.sent()
        assert service.call_args.args[0] == 'postmaster'
        assert service.call_args.args[2] == ('mail.probeland.test', 587)
        assert service.call_args.kwargs == {'use_tls': True, 'timeout': 30}

    def test_the_timeout_it_is_told_to_use(self, env, smtp, monkeypatch):
        """Without one, a mail server that accepts the connection and then says nothing holds a Celery worker for good.
        """
        monkeypatch.setitem(current_app.config, 'MAIL_TIMEOUT', 7)
        assert self.sent().call_args.kwargs['timeout'] == 7

    def test_the_message_is_composed_and_sent(self, env, smtp):
        service = self.sent()
        mailer = service.return_value
        mailer.set_message.assert_called_once_with('text', 'a subject',
                                                   'Probeland <a@b.test>',
                                                   '<p>x</p>')
        mailer.set_recipients.assert_called_once_with(['c@d.test'])
        mailer.connect.assert_called_once()
        mailer.send_all.assert_called_once_with(close_connection=True)

    def test_a_reply_to_address_when_one_is_given(self, env, smtp):
        service = self.sent(reply_to='admin@probeland.test')
        service.return_value.set_reply_to.assert_called_once_with(
            'admin@probeland.test')

    def test_and_none_when_it_is_not(self, env, smtp):
        service = self.sent()
        assert service.return_value.set_reply_to.call_count == 0

    def test_bounces_go_to_the_bounce_address(self, env, smtp):
        service = self.sent()
        service.return_value.set_return_path.assert_called_once_with('bounces@probeland.test')

    def test_and_to_the_sender_when_none_is_configured(self, env, smtp, monkeypatch):
        monkeypatch.setitem(current_app.config, 'BOUNCE_ADDRESS', '')
        service = self.sent()
        service.return_value.set_return_path.assert_called_once_with(None)

    def test_one_recipient_given_as_a_bare_string(self, env, smtp):
        """`send_topic_suggestion` passes `g.site.contact_email`, which is one address, not a list."""
        service = self.sent(recipients='admin@probeland.test')
        service.return_value.set_recipients.assert_called_once_with(
            ['admin@probeland.test'])


class TestSendingThroughAmazon:
    """send_async_email with an SES region set."""
    def sent(self, **kwargs):
        """Send one message and return the mocked boto3 factory and its client."""
        client = MagicMock()
        with patch('app.email.boto3.client', return_value=client) as factory:
            send_async_email(kwargs.pop('subject', 'a subject'),
                             kwargs.pop('sender', 'Probeland <a@b.test>'),
                             kwargs.pop('recipients', ['c@d.test']),
                             'text', '<p>x</p>',
                             kwargs.pop('reply_to', None))
        return factory, client

    def test_the_region_it_is_told_to_use(self, env, ses):
        factory, _ = self.sent()
        factory.assert_called_once_with('ses', region_name='eu-west-1')

    def test_what_is_sent(self, env, ses):
        _, client = self.sent()
        call = client.send_email.call_args.kwargs
        assert call['Destination'] == {'ToAddresses': ['c@d.test']}
        assert call['Message']['Subject']['Data'] == 'a subject'
        assert call['Message']['Body']['Text']['Data'] == 'text'
        assert call['Message']['Body']['Html']['Data'] == '<p>x</p>'
        assert call['Source'] == 'Probeland <a@b.test>'
        assert call['ReturnPath'] == 'bounces@probeland.test'
        assert 'ReplyToAddresses' not in call

    def test_a_reply_to_address_when_one_is_given(self, env, ses):
        _, client = self.sent(reply_to='admin@probeland.test')
        assert client.send_email.call_args.kwargs['ReplyToAddresses'] == \
            ['admin@probeland.test']

    def test_amazon_refusing_is_logged_and_reported(self, env, ses):
        error = ClientError({'Error': {'Code': 'MessageRejected',
                                       'Message': 'Email address is not verified'}},
                            'SendEmail')
        client = MagicMock()
        client.send_email.side_effect = error
        with patch('app.email.boto3.client', return_value=client):
            result = send_async_email('a subject', 'Probeland <a@b.test>',
                                      ['c@d.test'], 'text', '<p>x</p>', None)
        assert result == 'Email address is not verified'

    def test_a_local_development_sender_is_replaced(self, env, ses):
        """An ngrok tunnel's hostname is not a domain SES will send from."""
        _, client = self.sent(sender='PieFed <noreply@abc.ngrok.app>')
        assert client.send_email.call_args.kwargs['Source'] == \
            'PieFed <noreply@piefed.social>'
        assert client.send_email.call_args.kwargs['ReturnPath'] == \
            'bounces@piefed.social'


class TestAnInstanceThatHasConfiguredNeither:
    """With no path configured, sending does nothing."""
    def test_nothing_is_sent_and_nothing_raises(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'MAIL_SERVER', None)
        monkeypatch.setitem(current_app.config, 'AWS_REGION', None)
        monkeypatch.setitem(current_app.config, 'BOUNCE_ADDRESS', None)
        with patch('app.email.SMTPEmailService') as service, \
                patch('app.email.boto3.client') as amazon:
            assert send_async_email('a subject', 'a@b.test', ['c@d.test'],
                                    'text', '<p>x</p>', None) is None
        assert service.call_count == 0
        assert amazon.call_count == 0


class TestWhatIsSentToAnAccount:
    """A password reset and an address verification."""
    def test_a_password_reset(self, env):
        with patch('app.email.send_email') as send:
            send_password_reset_email(env.user)
        assert send.call_args.kwargs['recipients'] == [env.user.email]
        assert 'Reset Your Password' in send.call_args.args[0]
        assert send.call_args.kwargs['sender'].startswith('Probeland <')

    def test_a_password_reset_in_development_prints_the_link(self, env,
                                                             monkeypatch,
                                                             capsys):
        monkeypatch.setitem(current_app.config, 'DEBUG', True)
        with env.app.test_request_context('/'):
            g.site = db.session.get(Site, 1)
            with patch('app.email.send_email'):
                send_password_reset_email(env.user)
        assert 'reset_password' in capsys.readouterr().out

    def test_an_address_verification(self, env):
        env.user.verification_token = 'a-token'
        db.session.commit()
        with patch('app.email.send_email') as send:
            send_verification_email(env.user)
        assert send.call_args.kwargs['recipients'] == [env.user.email]
        assert 'verify your email address' in send.call_args.args[0]

    def test_the_body_of_a_verification_names_the_account(self, env):
        env.user.verification_token = 'a-token'
        db.session.commit()
        with patch('app.email.send_email') as send:
            send_verification_email(env.user)
        assert env.user.user_name in send.call_args.kwargs['text_body']


class TestWelcomingAnApprovedApplicant:
    """The mail sent when a registration is approved."""
    def test_the_instance_s_own_words_are_used_when_it_has_set_any(self, env):
        from app.utils import set_setting
        set_setting('registration_approved_email',
                    'Welcome aboard, **enjoy yourself**.')
        with patch('app.email.send_email') as send:
            send_registration_approved_email(env.user)
        assert 'enjoy yourself' in send.call_args.kwargs['html_body']

    def test_a_default_is_used_when_it_has_not(self, env):
        with patch('app.email.send_email') as send:
            send_registration_approved_email(env.user)
        assert 'has been approved' in send.call_args.kwargs['html_body']

    def test_the_plain_text_version_is_derived_from_the_html(self, env):
        with patch('app.email.send_email') as send:
            send_registration_approved_email(env.user)
        assert '<' not in send.call_args.kwargs['text_body']

    def test_replies_go_to_the_administrators(self, env):
        with patch('app.email.send_email') as send:
            send_registration_approved_email(env.user)
        assert send.call_args.kwargs['reply_to'] == 'admin@probeland.test'

    def test_an_instance_with_no_from_address_sends_as_its_contact(
            self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'MAIL_FROM', '')
        with patch('app.email.send_email') as send:
            send_registration_approved_email(env.user)
        assert send.call_args.kwargs['sender'] == \
            'Probeland <admin@probeland.test>'


class TestSuggestingATopic:
    """The mail a member's topic suggestion sends to the administrators."""
    def test_it_goes_to_the_administrators(self, env):
        community = make_community('probeland')
        db.session.commit()
        with patch('app.email.send_email') as send:
            send_topic_suggestion([community], env.user,
                                  'admin@probeland.test',
                                  'New topic suggestion', 'Gardening')
        assert send.call_args.kwargs['recipients'] == 'admin@probeland.test'
        assert 'Gardening' in send.call_args.kwargs['text_body']
        assert env.user.user_name in send.call_args.kwargs['text_body']


class TestConnectingToTheServer:
    """SMTPEmailService opening, securing and closing its connection."""
    def test_tls_opens_a_plain_connection_and_upgrades_it(self, env):
        service = a_service(use_tls=True)
        plain, secure = service.constructors
        assert plain.call_args.args == ('mail.probeland.test', 587)
        assert secure.call_count == 0
        service.connect()
        service.smtpserver.starttls.assert_called_once()
        assert service.connected is True

    def test_the_upgrade_checks_the_server_certificate(self, env):
        """smtplib's default context verifies nothing, so anyone on the path could pose as the server and read the
        password the login sends next.
        """
        service = a_service(use_tls=True)
        service.connect()
        assert_verifying(service.smtpserver.starttls.call_args.kwargs['context'])

    def test_without_tls_it_opens_an_ssl_connection(self, env):
        service = a_service(use_tls=False)
        plain, secure = service.constructors
        assert secure.call_args.args == ('mail.probeland.test', 587)
        assert plain.call_count == 0
        service.connect()
        assert service.smtpserver.starttls.call_count == 0

    @pytest.mark.parametrize('use_tls', [True, False])
    def test_the_connection_has_a_timeout(self, env, use_tls):
        service = a_service(use_tls=use_tls)
        opened = service.constructors[0 if use_tls else 1]
        assert opened.call_args.kwargs['timeout'] == 30

    def test_the_ssl_connection_checks_the_server_certificate(self, env):
        service = a_service(use_tls=False)
        plain, secure = service.constructors
        assert_verifying(secure.call_args.kwargs['context'])

    def test_it_logs_in_when_it_has_credentials(self, env):
        service = a_service()
        service.connect()
        service.smtpserver.login.assert_called_once_with('postmaster',
                                                         'secret')

    def test_and_does_not_when_it_has_none(self, env):
        with patch('smtplib.SMTP'):
            service = SMTPEmailService('', '', ('mail.probeland.test', 587),
                                       use_tls=True)
        service.connect()
        assert service.smtpserver.login.call_count == 0

    def test_disconnecting(self, env):
        service = a_service()
        service.connect()
        service.disconnect()
        service.smtpserver.close.assert_called_once()
        assert service.connected is False

    def test_what_it_says_about_itself(self, env):
        service = a_service()
        described = str(service)
        assert 'mail.probeland.test' in described
        assert 'Connected: False' in described

    def test_what_it_says_about_itself_leaves_out_the_password(self, env):
        """Such a description can reach a log or a traceback."""
        described = str(a_service())
        assert 'postmaster' in described
        assert 'secret' not in described


class TestComposingTheMessage:
    """SMTPEmailService building the message and replacing parts of it."""
    def test_a_message_with_both_a_text_and_an_html_version(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test', '<p>x</p>')
        assert service.msg.is_multipart()
        assert service.msg['Subject'] == 'a subject'
        assert service.msg['From'] == 'a@b.test'
        assert service.msg['Message-ID'].endswith('@b.test>')
        assert service.msg['Date']

    def test_the_message_id_names_the_sender_s_domain_not_the_mail_server_s(self, env):
        """A Message-ID on the relay's domain instead of the From domain is a spam signal."""
        service = a_service()
        service.set_message('the text', 'a subject', 'Probeland <noreply@probeland.test>')
        assert service.msg['Message-ID'].endswith('@probeland.test>')

    def test_message_ids_differ(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        first = service.msg['Message-ID']
        service.set_message('the text', 'a subject', 'a@b.test')
        assert service.msg['Message-ID'] != first

    def test_a_sender_with_no_domain_falls_back_to_the_mail_server_s(self, env):
        service = a_service()
        service.set_message('the text', 'a subject')   # From is the login, 'postmaster'
        assert service.msg['Message-ID'].endswith('@mail.probeland.test>')

    def test_a_message_with_only_text(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        assert not service.msg.is_multipart()
        assert service.msg.get_payload() == 'the text'

    def test_a_message_with_no_sender_of_its_own_is_from_the_login(self, env):
        service = a_service()
        service.set_message('the text', 'a subject')
        assert service.msg['From'] == 'postmaster'

    def test_the_subject_can_be_replaced(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_subject('a different subject')
        assert service.msg['Subject'] == 'a different subject'

    def test_the_sender_can_be_replaced(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_from('c@d.test')
        assert service.msg['From'] == 'c@d.test'

    def test_a_reply_to_address_can_be_added(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_reply_to('e@f.test')
        assert service.msg['Reply-To'] == 'e@f.test'

    def test_one_click_unsubscribe_headers(self, env):
        """RFC 2369 and RFC 8058: mail clients show an unsubscribe button and POST to the link."""
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test', '<p>x</p>')
        service.set_list_unsubscribe('https://probeland.test/unsub/1/tok')
        assert service.msg['List-Unsubscribe'] == '<https://probeland.test/unsub/1/tok>'
        assert service.msg['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'

    def test_the_body_can_be_emptied(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.clear_message()
        assert service.msg.get_payload() == ''

    def test_the_text_of_a_plain_message_can_be_replaced(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_plaintext('different text')
        assert service.msg.get_payload() == 'different text'

    def test_the_text_of_a_multipart_message_can_be_replaced(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test', '<p>x</p>')
        service.set_plaintext('different text')
        assert 'different text' in service.msg.get_payload()[0].as_string()

    def test_the_html_of_a_multipart_message_can_be_replaced(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test', '<p>x</p>')
        service.set_html('<p>different</p>')
        assert '<p>different</p>' in service.msg.get_payload()[1].as_string()

    def test_html_cannot_be_set_on_a_message_that_has_none(self, env,
                                                           capsys):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        with pytest.raises(TypeError):
            service.set_html('<p>x</p>')
        assert 'Payload is not a list' in capsys.readouterr().out


class TestWhoTheMessageGoesTo:
    """The recipients SMTPEmailService accepts."""
    def test_a_list_of_recipients(self, env):
        service = a_service()
        service.set_recipients(['a@b.test', 'c@d.test'])
        assert service.recipients == ['a@b.test', 'c@d.test']

    def test_a_tuple_is_accepted_too(self, env):
        service = a_service()
        service.set_recipients(('a@b.test',))
        assert service.recipients == ('a@b.test',)

    def test_one_bare_address_is_refused(self, env):
        """A string is iterable, so accepting one would send a message per character."""
        service = a_service()
        with pytest.raises(TypeError, match='must be a list or tuple'):
            service.set_recipients('a@b.test')

    def test_one_more_can_be_added(self, env):
        service = a_service()
        service.set_recipients(['a@b.test'])
        service.add_recipient('c@d.test')
        assert service.recipients == ['a@b.test', 'c@d.test']


class TestSendingIt:
    """SMTPEmailService handing the message to the server."""
    def test_each_recipient_is_sent_their_own_copy(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test', 'c@d.test'])
        service.connect()
        sent = []
        service.smtpserver.send_message = lambda msg, from_addr=None: sent.append(msg['To'])
        service.send_all(close_connection=False)
        assert sent == ['a@b.test', 'c@d.test']

    def test_nobody_is_named_in_anybody_else_s_copy(self, env):
        """Each send replaces the To header rather than adding to it."""
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test', 'c@d.test'])
        service.connect()
        sent = []
        service.smtpserver.send_message = lambda msg, from_addr=None: sent.append(
            msg.as_string())
        service.send_all(close_connection=False)
        assert 'c@d.test' not in sent[0]

    def test_the_connection_is_closed_afterwards_if_asked(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test'])
        service.connect()
        service.send_all(close_connection=True)
        assert service.connected is False

    def test_and_left_open_if_not(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test'])
        service.connect()
        service.send_all(close_connection=False)
        assert service.connected is True

    def test_the_envelope_sender_is_the_bounce_address_when_one_is_set(self, env):
        """Bounces go to the envelope sender (Return-Path), not to From. Without this they land in MAIL_FROM's mailbox,
        which the bounce job would empty.
        """
        service = a_service()
        service.set_message('the text', 'a subject', 'Probeland <noreply@probeland.test>')
        service.set_return_path('bounces@probeland.test')
        service.set_recipients(['a@b.test'])
        service.connect()
        service.send_all(close_connection=False)
        assert service.smtpserver.send_message.call_args.kwargs['from_addr'] == 'bounces@probeland.test'

    def test_and_smtplib_takes_it_from_the_from_header_when_none_is(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'Probeland <noreply@probeland.test>')
        service.set_recipients(['a@b.test'])
        service.connect()
        service.send_all(close_connection=False)
        assert service.smtpserver.send_message.call_args.kwargs['from_addr'] is None

    def test_sending_before_connecting_is_refused(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test'])
        with pytest.raises(ConnectionError, match='Not connected'):
            service.send_all()


class TestHeadersThatCarryANewline:
    """Python's own library refuses these when the message is serialised, so an injected header never reaches the wire.
    """

    def test_a_subject(self, env):
        service = a_service()
        service.set_message('the text', 'Hello\nBcc: victim@example.test',
                            'a@b.test')
        service.set_recipients(['a@b.test'])
        service.connect()
        service.smtpserver.send_message = lambda msg, from_addr=None: msg.as_string()
        with pytest.raises(HeaderParseError):
            service.send_all(close_connection=False)

    def test_a_recipient(self, env):
        service = a_service()
        service.set_message('the text', 'a subject', 'a@b.test')
        service.set_recipients(['a@b.test\nBcc: victim@example.test'])
        service.connect()
        service.smtpserver.send_message = lambda msg, from_addr=None: msg.as_string()
        with pytest.raises(HeaderParseError):
            service.send_all(close_connection=False)


HARD_NAMES = ['Zoë Café', 'Example, LLC', 'Say "hi"', 'Zoë, Café', 'a <b@c.example>', 'Probeland']


def the_one_mailbox(header: str):
    """The mailbox a reader parses out of a From header as it goes on the wire, which must be exactly one."""
    parsed = message_from_bytes(f'From: {header}\r\n\r\n'.encode('ascii'), policy=email_policy.default)
    addresses = parsed['From'].addresses
    assert len(addresses) == 1, addresses
    return addresses[0]


class TestTheFromHeader:
    """from_header writes a site's name so that any reader finds one mailbox with the whole name."""
    @pytest.mark.parametrize('name', HARD_NAMES)
    def test_a_display_name_reaches_the_reader_whole(self, name):
        """Written by hand, a name holding a comma reads as two mailboxes, and a non-ASCII one is encoded with the
        address inside the encoded-word, which RFC 2047 §5 forbids.
        """
        header = from_header(name, 'noreply@probeland.test')
        assert header.isascii()
        mailbox = the_one_mailbox(header)
        assert (mailbox.display_name, mailbox.addr_spec) == (name, 'noreply@probeland.test')

    def test_a_plain_name_stays_as_it_was(self):
        assert from_header('Probeland', 'noreply@probeland.test') == 'Probeland <noreply@probeland.test>'

    def test_no_name_is_the_bare_address(self):
        assert from_header('', 'noreply@probeland.test') == 'noreply@probeland.test'

    @pytest.mark.parametrize('name', HARD_NAMES)
    def test_the_smtp_message_carries_it_whole(self, env, name):
        service = a_service()
        service.set_message('the text', 'a subject', from_header(name, 'noreply@probeland.test'), '<p>x</p>')
        wire = message_from_bytes(service.msg.as_bytes(), policy=email_policy.default)
        (mailbox,) = wire['From'].addresses
        assert (mailbox.display_name, mailbox.addr_spec) == (name, 'noreply@probeland.test')
        assert service.msg['Message-ID'].endswith('@probeland.test>')

    @pytest.mark.parametrize('send', [
        send_password_reset_email,
        send_verification_email,
        send_registration_approved_email,
        lambda user: send_prepaid_reminder(user, 'Supporter', datetime(2026, 1, 2), 3),
        lambda user: send_topic_suggestion([], user, 'admin@probeland.test', 'New topic suggestion', 'Gardening'),
    ])
    @pytest.mark.parametrize('name', ['Zoë, Café', 'Example, LLC'])
    def test_every_message_is_from_the_site_by_its_whole_name(self, env, send, name):
        env.user.verification_token = 'a-token'
        g.site.name = name
        db.session.commit()
        with patch('app.email.send_email') as sent:
            send(env.user)
        mailbox = the_one_mailbox(sent.call_args.kwargs['sender'])
        assert mailbox.display_name == name and mailbox.addr_spec == current_app.config['MAIL_FROM']


def test_no_from_header_is_built_by_hand():
    """Every From goes through from_header: one written as f'{name} <{address}>' breaks on a comma or a non-ASCII name.
    """
    hand_built = re.compile(r'''f['"][^'"\n]*\} <\{[^}\n]*(MAIL_FROM|mail_from)[^}\n]*\}>''')
    found = [f'{path}:{number}' for path in sorted(Path('app').rglob('*.py'))
             for number, line in enumerate(path.read_text().splitlines(), 1) if hand_built.search(line)]
    assert found == []
