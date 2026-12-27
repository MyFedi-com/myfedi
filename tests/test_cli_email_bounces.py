"""`flask process_email_bounces` (app/cli.py), run by email_notifs.sh. It reads every message in the bounce inbox (IMAP
or POP3), counts one bounce for each account whose address the first text part of a multipart message names, deletes
every message it read, and turns an account's email off once it has bounced often enough.

The bounces here are shaped like real non-delivery reports: RFC 3464's `multipart/report`, whose readable first part
Postfix writes as text/plain and Exchange as multipart/alternative.
"""
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest
from flask import current_app

from app import cli, db
from app.models import CronJobLog, User
from tests.factories import make_instance, make_user

SERVER = 'test.piefed.local'   # tests/conftest.py's SERVER_NAME


def postfix_dsn(recipient: str, *, reporting_mta: str = f'mail.{SERVER}') -> bytes:
    """A Postfix bounce: the readable part names the reporting host and the failed recipient, then come the
    delivery-status part and the returned message's headers.
    """
    return f"""From: MAILER-DAEMON@{reporting_mta} (Mail Delivery System)
To: noreply@{SERVER}
Subject: Undelivered Mail Returned to Sender
Auto-Submitted: auto-replied
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status;
\tboundary="4C0A2E0B1F.1733990000/{reporting_mta}"

This is a MIME-encapsulated message.

--4C0A2E0B1F.1733990000/{reporting_mta}
Content-Description: Notification
Content-Type: text/plain; charset=us-ascii

This is the mail system at host {reporting_mta}.

I'm sorry to have to inform you that your message could not
be delivered to one or more recipients. It's attached below.

For further assistance, please send mail to postmaster.

                   The mail system

<{recipient}>: host mx.example.net[192.0.2.25] said: 550 5.1.1
    <{recipient}>: Recipient address rejected: User unknown in virtual mailbox
    table (in reply to RCPT TO command)

--4C0A2E0B1F.1733990000/{reporting_mta}
Content-Description: Delivery report
Content-Type: message/delivery-status

Reporting-MTA: dns; {reporting_mta}
Arrival-Date: Thu, 12 Dec 2026 06:00:00 +0000 (UTC)

Final-Recipient: rfc822; {recipient}
Original-Recipient: rfc822;{recipient}
Action: failed
Status: 5.1.1
Remote-MTA: dns; mx.example.net
Diagnostic-Code: smtp; 550 5.1.1 <{recipient}>: Recipient address rejected: User
    unknown in virtual mailbox table

--4C0A2E0B1F.1733990000/{reporting_mta}
Content-Description: Undelivered Message Headers
Content-Type: text/rfc822-headers

From: noreply@{SERVER}
To: {recipient}
Subject: [PieFed] You have unread notifications

--4C0A2E0B1F.1733990000/{reporting_mta}--
""".encode()


def exchange_ndr(recipient: str) -> bytes:
    """An Exchange / Office 365 NDR: multipart/report whose first part is multipart/alternative (text, then HTML)."""
    user, domain = recipient.split('@')
    return f"""From: postmaster@outlook.example
To: noreply@{SERVER}
Subject: Undeliverable: [PieFed] You have unread notifications
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="_000_ndr_"

--_000_ndr_
Content-Type: multipart/alternative; boundary="_002_alt_"

--_002_alt_
Content-Type: text/plain; charset="us-ascii"

Your message to {recipient} couldn't be delivered.
{user} wasn't found at {domain}.

--_002_alt_
Content-Type: text/html; charset="us-ascii"

<p>Your message to <b>{recipient}</b> couldn't be delivered.</p>

--_002_alt_--

--_000_ndr_
Content-Type: message/delivery-status

Reporting-MTA: dns;outlook.example

Final-Recipient: rfc822;{recipient}
Action: failed
Status: 5.1.10
Diagnostic-Code: smtp;550 5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found by SMTP address lookup

--_000_ndr_--
""".encode()


def out_of_office(sender: str) -> bytes:
    """A plain single-part auto-reply: not a report, and it names an address too."""
    message = EmailMessage()
    message['From'] = sender
    message['Subject'] = 'Automatic reply: [PieFed] You have unread notifications'
    message.set_content(f'I am away until Monday. For urgent matters write to deputy@example.net. -- {sender}')
    return message.as_bytes()


def deeply_nested(recipient: str) -> bytes:
    """multipart/mixed > multipart/related > multipart/alternative: the first text is two levels down, deeper than
    the parser looks."""
    outer = MIMEMultipart('mixed')
    related = MIMEMultipart('related')
    alternative = MIMEMultipart('alternative')
    alternative.attach(MIMEText(f'Delivery to {recipient} failed.', 'plain'))
    related.attach(alternative)
    outer.attach(related)
    return outer.as_bytes()


class FakeIMAP:
    """The imaplib.IMAP4_SSL calls the command makes, over the raw messages in `inbox`. `refuse` makes the login fail;
    `instances` holds each connection made.
    """
    instances = []

    def __init__(self, host, port):
        self.host, self.port = host, port
        self.calls = []
        self.messages = list(FakeIMAP.inbox)
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.calls.append(('login', user, password))
        if FakeIMAP.refuse:
            raise cli.imaplib.IMAP4.error('[AUTHENTICATIONFAILED] Invalid credentials (Failure)')
        return 'OK', [b'LOGIN completed']

    def select(self, mailbox):
        self.calls.append(('select', mailbox))
        return 'OK', [str(len(self.messages)).encode()]

    def search(self, charset, criterion):
        self.calls.append(('search', criterion))
        return 'OK', [b' '.join(str(n).encode() for n in range(1, len(self.messages) + 1))]

    def fetch(self, num, parts):
        raw = self.messages[int(num) - 1]
        return 'OK', [(num + b' (RFC822 {%d}' % len(raw), raw), b')']

    def store(self, num, command, flags):
        self.calls.append(('store', num, command, flags))
        return 'OK', [b'']

    def expunge(self):
        self.calls.append(('expunge',))
        return 'OK', [b'']

    def close(self):
        self.calls.append(('close',))
        return 'OK', [b'']


class FakePOP3:
    """The poplib.POP3 calls the command makes, over the raw messages in `inbox`. Like poplib, retr returns the message
    as lines without their line endings.
    """
    instances = []

    def __init__(self, host, port):
        self.host, self.port = host, port
        self.calls = []
        self.messages = list(FakePOP3.inbox)
        FakePOP3.instances.append(self)

    def user(self, name):
        self.calls.append(('user', name))

    def pass_(self, password):
        self.calls.append(('pass_', password))

    def list(self):
        return b'+OK', [b'%d %d' % (n, len(raw)) for n, raw in enumerate(self.messages, 1)], 0

    def retr(self, msg_id):
        raw = self.messages[int(msg_id) - 1]
        return b'+OK', raw.split(b'\n'), len(raw)

    def dele(self, msg_id):
        self.calls.append(('dele', msg_id))

    def quit(self):
        self.calls.append(('quit',))


@pytest.fixture
def bounces(app, db_session, monkeypatch):
    """Two local accounts that want email, and a command connected to empty fake inboxes."""
    instance = make_instance(SERVER, software='piefed')
    make_user(instance, 'founder', local=True)
    alice = make_user(instance, 'alice', local=True)
    alice.email = 'alice@example.net'
    bob = make_user(instance, 'bob', local=True)
    bob.email = 'bob@example.org'
    for user in (alice, bob):
        user.newsletter = True
        user.email_unread = True
    db.session.commit()
    FakeIMAP.instances, FakeIMAP.inbox, FakeIMAP.refuse = [], [], False
    FakePOP3.instances, FakePOP3.inbox = [], []
    monkeypatch.setattr('app.cli.imaplib.IMAP4_SSL', FakeIMAP)
    monkeypatch.setattr('app.cli.poplib.POP3', FakePOP3)
    for key, value in {'BOUNCE_HOST': 'imap.example', 'BOUNCE_HOST_TYPE': 'imap', 'BOUNCE_USERNAME': 'bounces',
                       'BOUNCE_PASSWORD': 'secret'}.items():
        monkeypatch.setitem(app.config, key, value)
    cli.register(app)
    return alice, bob


def run(app):
    result = app.test_cli_runner().invoke(args=['process_email_bounces'])
    db.session.expire_all()
    return result


def state(user):
    """(bounces, newsletter, email_unread) as stored."""
    user = db.session.get(User, user.id)
    return user.bounces, user.newsletter, user.email_unread


def test_a_postfix_bounce_counts_once_for_the_recipient_and_is_deleted(app, bounces):
    alice, bob = bounces
    alice.bounces = None   # rows from before the column had a default
    db.session.commit()
    FakeIMAP.inbox = [postfix_dsn(alice.email)]

    result = run(app)

    assert result.exit_code == 0, result.output
    assert state(alice) == (1, True, True)
    assert state(bob) == (0, True, True)
    imap, = FakeIMAP.instances
    assert (imap.host, imap.port) == ('imap.example', 993)
    assert imap.calls == [('login', 'bounces', 'secret'), ('select', 'Inbox'), ('search', 'ALL'),
                          ('store', b'1', '+FLAGS', '\\Deleted'), ('expunge',), ('close',)]
    assert CronJobLog.query.filter_by(name='process_email_bounces').count() == 1


def test_the_servers_own_addresses_in_a_bounce_are_not_counted(app, bounces):
    """A report names its reporting host and our own sender, in any case; neither counts, even for an account with such
    an address.
    """
    alice, bob = bounces
    bob.email = f'postmaster@{SERVER}'
    db.session.commit()
    FakeIMAP.inbox = [postfix_dsn(f'MAILER-DAEMON@{SERVER.upper()}')]

    run(app)

    assert state(bob) == (0, True, True)


def test_an_exchange_ndr_is_read_from_its_alternative_text_part(app, bounces):
    alice, bob = bounces
    FakeIMAP.inbox = [exchange_ndr(bob.email)]

    run(app)

    assert state(bob) == (1, True, True)
    assert state(alice) == (0, True, True)


@pytest.mark.parametrize('message', [pytest.param(out_of_office('alice@example.net'), id='single part'),
                                     pytest.param(deeply_nested('alice@example.net'), id='nested two deep')])
def test_a_message_without_a_readable_first_text_part_counts_nothing_but_is_still_deleted(app, bounces, message):
    """Every message read is deleted, whether or not it was a bounce the parser understood."""
    alice, bob = bounces
    FakeIMAP.inbox = [message]

    run(app)

    assert state(alice) == (0, True, True)
    assert ('store', b'1', '+FLAGS', '\\Deleted') in FakeIMAP.instances[0].calls
    assert ('expunge',) in FakeIMAP.instances[0].calls


def test_an_empty_inbox_expunges_nothing(app, bounces):
    run(app)

    assert FakeIMAP.instances[0].calls[-1] == ('close',)
    assert ('expunge',) not in FakeIMAP.instances[0].calls


def test_two_bounces_for_one_address_in_one_run_count_once(app, bounces):
    """A burst of reports about one mailing is one bounce."""
    alice, bob = bounces
    FakeIMAP.inbox = [postfix_dsn(alice.email), exchange_ndr(alice.email), postfix_dsn(bob.email)]

    run(app)

    assert state(alice) == (1, True, True)
    assert state(bob) == (1, True, True)
    assert [call for call in FakeIMAP.instances[0].calls if call[0] == 'store'] == \
        [('store', n, '+FLAGS', '\\Deleted') for n in (b'1', b'2', b'3')]


def test_a_bounce_naming_the_address_in_other_case_counts_for_the_account(app, bounces):
    """Mail systems may echo a recipient in another case, and sign-in compares addresses without case too."""
    alice, bob = bounces
    FakeIMAP.inbox = [postfix_dsn('Alice@EXAMPLE.net'), postfix_dsn('alice@example.NET')]

    run(app)

    assert state(alice) == (1, True, True)  # two spellings of one address are one bounce
    assert state(bob) == (0, True, True)


def test_email_is_turned_off_at_the_fourth_bounce(app, bounces):
    """The owner's threshold: a run that finds more than 2 turns off the newsletter and the unread-notifications email
    instead of counting further.
    """
    alice, bob = bounces
    seen = []
    for _ in range(4):
        FakeIMAP.inbox = [postfix_dsn(alice.email)]
        run(app)
        seen.append(state(alice))

    assert seen == [(1, True, True), (2, True, True), (3, True, True), (3, False, False)]


def test_every_account_with_the_bounced_address_counts_it(app, bounces):
    alice, bob = bounces
    bob.email = alice.email
    alice.bounces = 0
    db.session.commit()
    FakeIMAP.inbox = [postfix_dsn(alice.email)]

    run(app)

    assert state(alice) == (1, True, True)
    assert state(bob) == (1, True, True)


def test_pop3_reads_counts_and_deletes_each_message(app, bounces, monkeypatch):
    alice, bob = bounces
    monkeypatch.setitem(current_app.config, 'BOUNCE_HOST_TYPE', 'POP3')   # compared case-insensitively
    FakePOP3.inbox = [postfix_dsn(alice.email), exchange_ndr(bob.email), out_of_office('carol@example.com'),
                      deeply_nested('dave@example.com'), postfix_dsn(f'MAILER-DAEMON@{SERVER}')]

    result = run(app)

    assert result.exit_code == 0, result.output
    assert state(alice) == (1, True, True) and state(bob) == (1, True, True)
    pop, = FakePOP3.instances
    assert (pop.host, pop.port) == ('imap.example', 110)
    assert pop.calls == [('user', 'bounces'), ('pass_', 'secret'), *[('dele', str(n)) for n in range(1, 6)],
                         ('quit',)]
    assert FakeIMAP.instances == []


@pytest.mark.parametrize('host, host_type', [('', 'imap'), ('imap.example', 'exchange')])
def test_no_bounce_host_or_an_unknown_type_connects_to_nothing(app, bounces, monkeypatch, host, host_type):
    """Without BOUNCE_HOST (the default) the job only logs its run; an unknown BOUNCE_HOST_TYPE reads no mailbox."""
    monkeypatch.setitem(current_app.config, 'BOUNCE_HOST', host)
    monkeypatch.setitem(current_app.config, 'BOUNCE_HOST_TYPE', host_type)

    result = run(app)

    assert result.exit_code == 0
    assert FakeIMAP.instances == [] and FakePOP3.instances == []
    assert CronJobLog.query.filter_by(name='process_email_bounces').count() == 1


def test_a_refused_login_fails_the_job_and_changes_no_account(app, bounces):
    """The error must reach email_notifs.sh, which carries on with the next job."""
    alice, bob = bounces
    FakeIMAP.refuse = True
    FakeIMAP.inbox = [postfix_dsn(alice.email)]

    result = run(app)

    assert isinstance(result.exception, cli.imaplib.IMAP4.error)
    assert state(alice) == (0, True, True)
    assert CronJobLog.query.filter_by(name='process_email_bounces').count() == 0
    assert [call[0] for call in FakeIMAP.instances[0].calls] == ['login']


def test_a_stored_count_carries_on_from_where_it_was(app, bounces):
    """The job never resets a count."""
    alice, bob = bounces
    alice.bounces = 2
    db.session.commit()
    FakeIMAP.inbox = [postfix_dsn(alice.email)]

    run(app)

    assert state(alice) == (3, True, True)
