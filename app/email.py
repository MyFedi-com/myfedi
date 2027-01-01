import html
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from typing import List

import boto3
from botocore.exceptions import ClientError
from flask import current_app, render_template, url_for, flash
from flask_babel import _, ngettext  # todo: set the locale based on account_id so that _() works

from app.extensions import celery, db
from app.branding import branding_for
from app.mail_transport import message_id, tls_context
from app.models import Site
from app.storefront import primary_domain, primary_storefront, home_storefront, storefront_url
from app.storefront_links import storefront_html
from app.utils import get_setting, markdown_to_html, html_to_text
from app.cms import plans_page_url
from app.messaging.render import Value, overridden

CHARSET = "UTF-8"


def from_header(name: str, address: str) -> str:
    """A From header value for `address` under the display name `name`: a name with a comma, quote or other special is
    quoted (RFC 5322 §3.2.5, §3.4), a non-ASCII one is an RFC 2047 encoded-word, of the name alone and never the
    address (RFC 2047 §5)."""
    return formataddr((name, address), charset=CHARSET)


def mail_name(user=None) -> str:
    """The name mail to `user` goes by: their home domain's display name, its own or else Site's; the primary domain's
    for mail to no account. Read through `branding_for`, because a Celery task or a cron job has no request's site row.
    """
    return branding_for(user.home_domain() if user is not None else primary_domain()).name


def brand_name(user=None) -> str:
    """The name mail to `user` calls the service by, in its subject and sign-off: `mail_name`, else PieFed's own when
    the domain names itself nowhere."""
    return mail_name(user) or _('PieFed')


def send_password_reset_email(user):
    token = user.get_reset_password_token()
    with home_storefront(user):  # the link lands on the domain the account logs in on
        if current_app.debug:
            flash(_('Check the console for a link.'), 'warning')
            print(url_for('auth.reset_password', token=token, _external=True))
        custom = overridden('password_reset', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)),
            'reset_url': Value(url_for('auth.reset_password', token=token, _external=True))})
        text_body = custom.text_body if custom else render_template('email/reset_password.txt', user=user, token=token)
        html_body = custom.html_body if custom else render_template('email/reset_password.html', user=user, token=token)
    send_email(custom.subject if custom else _('[%(name)s] Reset Your Password', name=brand_name(user)),
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_address_taken_email(user, changing=False):
    """Somebody signed up with `user`'s address, or (`changing`) asked for it for an account they have: said to its
    holder alone, never on the page."""
    with home_storefront(user):
        text_body = render_template('email/address_taken.txt', user=user, changing=changing)
        html_body = render_template('email/address_taken.html', user=user, changing=changing)
    send_email(_('[%(name)s] You already have an account', name=brand_name(user)),
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_verification_email(user, new_address=None):
    """The link that checks `user`'s address or, with `new_address`, the one that gives the account that address: sent
    there, and nothing changes until it is opened."""
    if not user.email and not new_address:  # signed up with an address another account has (create_new_user)
        return
    with home_storefront(user):
        verify_url = url_for('auth.change_email', token=user.get_change_email_token(new_address), _external=True) \
            if new_address else url_for('auth.verify_email', token=user.verification_token, _external=True)
        custom = overridden('verify_email', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)),
            'verify_url': Value(verify_url)})
        text_body = custom.text_body if custom else render_template('email/verification.txt', user=user, verify_url=verify_url)
        html_body = custom.html_body if custom else render_template('email/verification.html', user=user, verify_url=verify_url)
    send_email(custom.subject if custom else _('[%(name)s] Please verify your email address', name=brand_name(user)),
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[new_address or user.email],
               text_body=text_body,
               html_body=html_body)


def send_prepaid_reminder(user, plan: str, ends, days_left: int) -> None:
    """A period paid for in advance is about to run out, and doesn't renew by itself: sent daily from ten days before,
    encouraging the member to renew."""
    with home_storefront(user):
        renew_url = plans_page_url(external=True)
        custom = overridden('subscription_expiring', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)), 'plan': Value(plan),
            'expiry_date': Value(ends.strftime('%Y-%m-%d')), 'days_left': Value(str(days_left)),
            'renew_url': Value(renew_url)})
        context = dict(user=user, plan=plan, ends=ends, days_left=days_left, renew_url=renew_url)
        text_body = custom.text_body if custom else render_template('email/prepaid_reminder.txt', **context)
        html_body = custom.html_body if custom else render_template('email/prepaid_reminder.html', **context)
    if custom:
        subject = custom.subject
    elif days_left > 1:
        subject = ngettext('Your subscription runs out in %(num)d day - renew it to keep it going',
                           'Your subscription runs out in %(num)d days - renew it to keep it going', days_left)
    elif days_left == 1:
        subject = _('Your subscription runs out tomorrow - renew it to keep it going')
    else:
        subject = _('Your subscription runs out today - renew it to keep it going')
    send_email(subject,
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_organizer_reward_email(user, event: str, plan: str, until, threshold: int) -> None:
    """The organizer reward: `event` 'granted', a free period until `until` because `threshold` of the members they
    referred are paying; or 'not_renewed', no longer free after `until`. The caller words it in the member's language.
    """
    granted = event == 'granted'
    key = 'organizer_reward_granted' if granted else 'organizer_reward_ended'
    date = until.strftime('%Y-%m-%d')
    with home_storefront(user):
        renew_url = plans_page_url(external=True)
        custom = overridden(key, {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)), 'plan': Value(plan),
            'free_until': Value(date), 'threshold': Value(str(threshold)), 'renew_url': Value(renew_url)})
        context = dict(user=user, plan=plan, date=date, threshold=threshold, renew_url=renew_url)
        text_body = custom.text_body if custom else render_template(f'email/{key}.txt', **context)
        html_body = custom.html_body if custom else render_template(f'email/{key}.html', **context)
    if custom:
        subject = custom.subject
    elif granted:
        subject = _('Your membership is free until %(date)s', date=date)
    else:
        subject = _('Your membership is not free after %(date)s', date=date)
    send_email(subject,
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_member_site_email(user, domain: str, subject: str, paragraphs: list[str], last_day) -> None:
    """The site `user` runs has been frozen, its last day is near, or it has passed: `paragraphs` say which and what
    follows. The caller words them, in the member's language (app.member_site_states)."""
    with home_storefront(user):
        renew_url = plans_page_url(external=True)
        custom = overridden('member_site', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)), 'domain': Value(domain),
            'news': Value(' '.join(paragraphs)), 'last_day': Value(last_day.isoformat()), 'renew_url': Value(renew_url)})
        context = dict(user=user, paragraphs=paragraphs, renew_url=renew_url)
        text_body = custom.text_body if custom else render_template('email/member_site.txt', **context)
        html_body = custom.html_body if custom else render_template('email/member_site.html', **context)
    send_email(custom.subject if custom else subject,
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_site_works_email(user, domain: str) -> None:
    """The site `user` runs works for the first time (app.domain_check). In the language the caller has forced."""
    site_url = f'https://{domain}'
    with home_storefront(user):
        custom = overridden('site_works', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)), 'domain': Value(domain),
            'domain_url': Value(site_url)})
        context = dict(user=user, domain=domain, domain_url=site_url)
        text_body = custom.text_body if custom else render_template('email/site_works.txt', **context)
        html_body = custom.html_body if custom else render_template('email/site_works.html', **context)
    send_email(custom.subject if custom else _('%(domain)s works now.', domain=domain),
               sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
               recipients=[user.email],
               text_body=text_body,
               html_body=html_body)


def send_registration_approved_email(user):
    subject = _('Your application has been approved - welcome to %(name)s', name=brand_name(user))
    body = get_setting('registration_approved_email', '')
    with home_storefront(user):
        unsubscribe = url_for('user.user_newsletter_unsubscribe', user_id=user.id, token=user.verification_token,
                              _external=True) if user.verification_token else None
        custom = overridden('welcome', {
            'name': Value(user.display_name()), 'site_name': Value(mail_name(user)),
            'site_url': Value(storefront_url())}, unsubscribe, _('Unsubscribe from the newsletter'))
        if custom:  # the admin's override comes before the older body setting
            subject, body = custom.subject, custom.html_body
        elif body:
            # markdown_to_html moves our hosts onto the canonical one, for stored text; this is mail to one account
            body = render_template('email/welcome.html', user=user, email_body=storefront_html(markdown_to_html(body)))
        else:
            # built as HTML, not Markdown: markdown_to_html moves our hosts onto the canonical one, for stored text
            url = html.escape(storefront_url())
            body = render_template('email/welcome.html', user=user,
                                   email_body=f'<p>Your account at <a href="{url}">{url}</a> has been approved. Welcome!</p>')
    contact_email = db.session.get(Site, 1).contact_email  # read here: a Celery task has no request's site row
    mail_from = current_app.config["MAIL_FROM"] if current_app.config["MAIL_FROM"] else contact_email
    send_email(subject,
               sender=from_header(mail_name(user), mail_from),
               recipients=[user.email],
               text_body=custom.text_body if custom else html_to_text(body),
               html_body=body, reply_to=contact_email, list_unsubscribe=unsubscribe if custom else None)


def send_topic_suggestion(communities_for_topic, user, recipients, subject, topic_name):
    site_name = mail_name()  # mail to the admins, not to an account: the primary domain's
    with primary_storefront():  # to several admins, not to the member suggesting
        text_body = render_template('email/suggested_topic.txt', site_name=site_name,
                                    current_user_name=user.user_name, topic_name=topic_name,
                                    communities_for_topic=communities_for_topic)
        html_body = render_template('email/suggested_topic.html', site_name=site_name,
                                    current_user_name=user.user_name, topic_name=topic_name,
                                    communities_for_topic=communities_for_topic)
    send_email(subject,
               sender=from_header(site_name, current_app.config["MAIL_FROM"]),
               recipients=recipients, text_body=text_body, html_body=html_body)


@celery.task
def send_async_email(subject, sender, recipients, text_body, html_body, reply_to, list_unsubscribe=None):
    if 'ngrok.app' in sender:  # for local development
        sender = 'PieFed <noreply@piefed.social>'
        return_path = 'bounces@piefed.social'
    else:
        return_path = current_app.config['BOUNCE_ADDRESS']
    # NB email will not be sent if you have not verified your domain name as an 'Identity' inside AWS SES
    if isinstance(recipients, str):
        recipients = [recipients]
    with current_app.app_context():
        if current_app.config['MAIL_SERVER']:
            email_sender = SMTPEmailService(current_app.config['MAIL_USERNAME'],
                                            current_app.config['MAIL_PASSWORD'],
                                            (current_app.config['MAIL_SERVER'], current_app.config['MAIL_PORT']),
                                            use_tls=current_app.config['MAIL_USE_TLS'],
                                            timeout=current_app.config['MAIL_TIMEOUT'])
            email_sender.set_message(text_body, subject, sender, html_body)  # sender = 'John Doe <j.doe@server.com>'
            if reply_to:
                email_sender.set_reply_to(reply_to)
            email_sender.set_return_path(return_path or None)
            if list_unsubscribe:
                email_sender.set_list_unsubscribe(list_unsubscribe)
            email_sender.set_recipients(recipients)
            email_sender.connect()
            email_sender.send_all(close_connection=True)
        elif current_app.config['AWS_REGION']:
            try:
                # Create a new SES resource and specify a region.
                amazon_client = boto3.client('ses', region_name=current_app.config['AWS_REGION'])
                # Provide the contents of the email.
                if reply_to is None:
                    amazon_client.send_email(
                        Destination={'ToAddresses': recipients},
                        Message={
                            'Body': {
                                'Html': {
                                    'Charset': CHARSET, 'Data': html_body,
                                },
                                'Text': {
                                    'Charset': CHARSET, 'Data': text_body,
                                },
                            },
                            'Subject': {
                                'Charset': CHARSET, 'Data': subject,
                            },
                        },
                        Source=sender,
                        ReturnPath=return_path)
                else:
                    amazon_client.send_email(
                        Destination={'ToAddresses': recipients},
                        Message={
                            'Body': {
                                'Html': {
                                    'Charset': CHARSET, 'Data': html_body,
                                },
                                'Text': {
                                    'Charset': CHARSET, 'Data': text_body,
                                },
                            },
                            'Subject': {
                                'Charset': CHARSET, 'Data': subject,
                            },
                        },
                        Source=sender,
                        ReturnPath=return_path,
                        ReplyToAddresses=[reply_to])
                    # message.attach_alternative("...AMPHTML content...", "text/x-amp-html")
            except ClientError as e:
                current_app.logger.error('Failed to send email. ' + e.response['Error']['Message'])
                return e.response['Error']['Message']


def send_email(subject, sender, recipients: List[str], text_body, html_body, reply_to=None, list_unsubscribe=None):
    """`list_unsubscribe`: for mail an account opted into, the URL that opts it out, sent as List-Unsubscribe with
    one-click POST (RFC 8058) over SMTP. SES's send_email takes no custom headers, so the SES path leaves it out."""
    if current_app.debug:
        send_async_email(subject, sender, recipients, text_body, html_body, reply_to, list_unsubscribe)
    else:
        send_async_email.delay(subject, sender, recipients, text_body, html_body, reply_to, list_unsubscribe)


class SMTPEmailService:
    """
    Contains email contents, connection settings and recipient settings. Has functions to compose and send mail. MailSenders are tied to an SMTP server, which must be specified when the instance is created. The default SMTP server is Google's Gmail server, with a connection over TLS.
    :param in_username: Username for mail server login (required)
    :param in_password: Password for mail server login (required)
    :param in_server: SMTP server to connect to
    :param use_tls: Select whether to connect over SSL (False) or TLS (True). Keep in mind that SMTP servers use different ports for SSL and TLS.
    :param timeout: Seconds to wait on the server before giving up, so a silent server cannot hold a worker for good
    """

    def __init__(self, in_username, in_password, in_server, use_tls, timeout=30):
        self.username = in_username
        self.password = in_password
        self.server_name = in_server[0]
        self.server_port = in_server[1]
        self.use_tls = use_tls

        if not self.use_tls:
            self.smtpserver = smtplib.SMTP_SSL(self.server_name, self.server_port, timeout=timeout,
                                               context=tls_context())
        else:
            self.smtpserver = smtplib.SMTP(self.server_name, self.server_port, timeout=timeout)
        self.connected = False
        self.recipients = []
        self.return_path = None

    def __str__(self):
        return "Type: Mail Sender \n" \
               "Connection to server {}, port {} \n" \
               "Connected: {} \n" \
               "Username: {}".format(
            self.server_name, self.server_port, self.connected, self.username)

    def set_message(self, plaintext, subject="", in_from=None, htmltext=None):
        """
        Creates the MIME message to be sent by e-mail. Optionally allows adding subject and 'from' field. Sets up empty recipient fields. To use html messages specify an htmltext input
        :param plaintext: Plaintext email body (required even when HTML message is specified, as fallback)
        :param subject: Subject line (optional)
        :param in_from: Sender address (optional, whether this setting is copied by the SMTP server depends on the server's settings)
        :param htmltext: HTML version of the email body (optional) (If you want to use an HTML message but set it later, pass an empty string here)
        """

        if htmltext is not None:
            self.html_ready = True
        else:
            self.html_ready = False

        if self.html_ready:
            # 'alternative' allows attaching an html version of the message later
            self.msg = MIMEMultipart('alternative')
            self.msg.attach(MIMEText(plaintext, 'plain'))
            self.msg.attach(MIMEText(htmltext, 'html'))
        else:
            self.msg = MIMEText(plaintext, 'plain')

        self.msg['Subject'] = subject
        if in_from is None:
            self.msg['From'] = self.username
        else:
            self.msg['From'] = in_from
        self.msg["To"] = None
        self.msg["CC"] = None
        self.msg["BCC"] = None
        self.msg["Message-ID"] = message_id(self.msg['From'], self.server_name)
        self.msg['Date'] = formatdate(localtime=True)

    def clear_message(self):
        """
        Remove the whole email body. If both plaintext and html are attached both are removed
        """
        self.msg.set_payload("")

    def set_subject(self, in_subject):
        self.msg.replace_header("Subject", in_subject)

    def set_from(self, in_from):
        self.msg.replace_header("From", in_from)
    
    def set_reply_to(self, reply_to):
        self.msg.add_header("Reply-To", reply_to)

    def set_list_unsubscribe(self, url):
        """RFC 2369's List-Unsubscribe and RFC 8058's one-click POST, which Gmail and Yahoo expect on opted-in mail."""
        self.msg['List-Unsubscribe'] = f'<{url}>'
        self.msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'

    def set_return_path(self, address):
        """The envelope sender, where bounces go. None leaves smtplib to take it from the From header."""
        self.return_path = address

    def set_plaintext(self, in_body_text):
        """
        Set plaintext message: replaces entire payload if no html is used, otherwise replaces the plaintext only
        :param in_body_text: Plaintext email body, replaces old plaintext email body
        """
        if not self.html_ready:
            self.msg.set_payload(in_body_text)
        else:
            payload = self.msg.get_payload()
            payload[0] = MIMEText(in_body_text)
            self.msg.set_payload(payload)

    def set_html(self, in_html):
        """
        Replace HTML version of the email body. The plaintext version is unaffected.
        :param in_html: HTML email body, replaces old HTML email body
        """
        try:
            payload = self.msg.get_payload()
            payload[1] = MIMEText(in_html, 'html')
            self.msg.set_payload(payload)
        except TypeError:
            print("ERROR: "
                  "Payload is not a list. Specify an HTML message with in_htmltext in MailSender.set_message()")
            raise

    def set_recipients(self, in_recipients):
        """
        Sets the list of recipients' email addresses. This is used by the email sending functions.
        :param in_recipients: All recipients to whom the email should be sent (Must be a list, even when there is only one recipient)
        """
        if not isinstance(in_recipients, (list, tuple)):
            raise TypeError(
                "Recipients must be a list or tuple, is {}".format(type(in_recipients)))

        self.recipients = in_recipients

    def add_recipient(self, in_recipient):
        """Adds a recipient to the back of the list
        :param in_recipient: Recipient email addresses
        """
        self.recipients.append(in_recipient)

    def connect(self):
        """
        Must be called before sending messages. Connects to SMTP server using the username and password.
        """
        if self.use_tls:
            self.smtpserver.starttls(context=tls_context())
        if self.username and self.password:
            self.smtpserver.login(self.username, self.password)
        self.connected = True
        # Separates "could not reach or log in to the SMTP server" from "reached it and the send failed".
        current_app.logger.debug('SMTP connected to %s', self.server_name)

    def disconnect(self):
        self.smtpserver.close()
        self.connected = False

    def send_all(self, close_connection=True):
        """Sends message to all specified recipients, one at a time. Optionally closes connection after sending. Close the connection after sending if you are not sending another batch of emails immediately after.
        :param close_connection: Should the connection to the server be closed after all emails have been sent (True) or not (False)
         """
        if not self.connected:
            raise ConnectionError(
                "Not connected to any server. Try self.connect() first")

        for recipient in self.recipients:
            self.msg.replace_header("To", recipient)
            self.smtpserver.send_message(self.msg, from_addr=self.return_path)

        if close_connection:
            self.disconnect()
