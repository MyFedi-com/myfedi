"""Two admin pages. A message to all members (/admin/messaging), unless it is a service notice, mails every local,
verified, unbanned account that takes the newsletter, and a mistake would mail strangers, or send a test to everybody.
The form for another instance also sets whether the instance chooser hides it.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.models import Instance, Site
from tests.factories import INSTANCE_SETTINGS, grant_permissions, COMMUNITY_ADMINISTRATION, grant_permission, make_instance, make_user


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.name = 'Test Site'
    g.site = site
    admin = make_user(api_baseline.instance_local, 'siteadmin', local=True)
    admin.verified = True
    admin.private_key = 'x'
    admin.email = 'admin@test.piefed.local'
    grant_permissions(admin, *INSTANCE_SETTINGS)
    # the instance form needs a different permission from the messages
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, site=site, admin=admin, client=client,
                           anonymous=app.test_client(), baseline=api_baseline)


def csrf(app, client):
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def a_subscriber(env, name, email):
    user = make_user(env.baseline.instance_local, name, local=True)
    user.email = email
    user.newsletter = True
    user.verified = True
    db.session.commit()
    return user


class TestSendingANewsletter:

    """A message to all members who take the newsletter, sent from /admin/messaging."""
    def _post(self, env, button='send_now', **fields):
        """Submit the message form. Returns the response and the mails it would have sent."""
        data = {'subject': 'Hello', 'body': 'plain *words*', 'audience': 'all', button: 'y',
                'csrf_token': csrf(env.app, env.client)}
        data.update(fields)
        sent = []
        # `mail_one` calls the `send_email` bound in app.messaging.messages
        with patch('app.messaging.messages.send_email',
                   side_effect=lambda subject, **kwargs: sent.append(dict(kwargs, subject=subject))):
            response = env.client.post('/admin/messaging/new', data=data)
        return response, sent

    def test_a_real_send_reaches_every_subscriber_once(self, env):
        """`User.newsletter` defaults to True, so the fixtures' own accounts are subscribers too. The two made here are
        counted by address, not by the length of the list.
        """
        first = a_subscriber(env, 'readerone', 'one@example.com')
        second = a_subscriber(env, 'readertwo', 'two@example.com')

        response, sent = self._post(env)

        assert response.status_code == 302
        addresses = sum((call['recipients'] for call in sent), [])
        assert addresses.count(first.email) == 1
        assert addresses.count(second.email) == 1
        assert {call['subject'] for call in sent} == {'Hello'}
        assert all('<em>words</em>' in call['html_body'] for call in sent)
        assert all('plain *words*' in call['text_body'] for call in sent)

    def test_a_test_send_is_one_email_to_the_admin(self, env):
        """Two subscribers exist, so one mail is not simply a short list."""
        a_subscriber(env, 'readerone', 'one@example.com')
        a_subscriber(env, 'readertwo', 'two@example.com')

        response, sent = self._post(env, button='send_test')

        assert response.status_code == 302
        assert len(sent) == 1
        assert sent[0]['recipients'] == [env.admin.email]

    def test_a_banned_subscriber_is_not_mailed(self, env):
        kept = a_subscriber(env, 'readerone', 'one@example.com')
        banned = a_subscriber(env, 'troublemaker', 'banned@example.com')
        banned.banned = True
        db.session.commit()

        _response, sent = self._post(env)

        addresses = sum((call['recipients'] for call in sent), [])
        assert kept.email in addresses
        assert banned.email not in addresses

    def test_an_account_that_did_not_subscribe_is_not_mailed(self, env):
        """The column is the member's consent."""
        subscribed = a_subscriber(env, 'readerone', 'one@example.com')
        other = make_user(env.baseline.instance_local, 'quiet', local=True)
        other.email = 'quiet@example.com'
        other.verified = True
        other.newsletter = False
        db.session.commit()

        _response, sent = self._post(env)

        addresses = sum((call['recipients'] for call in sent), [])
        assert subscribed.email in addresses
        assert other.email not in addresses

    def test_a_remote_account_is_not_mailed(self, env):
        """A remote account's email column holds what its own instance sent us. Its members are not ours to mail."""
        peer = make_instance('mailpeer.example')
        remote = make_user(peer, 'faraway')
        remote.email = 'faraway@mailpeer.example'
        remote.newsletter = True
        remote.verified = True
        db.session.commit()
        local = a_subscriber(env, 'readerone', 'one@example.com')

        _response, sent = self._post(env)

        addresses = sum((call['recipients'] for call in sent), [])
        assert local.email in addresses
        assert remote.email not in addresses

    def test_an_empty_form_sends_nothing(self, env):
        a_subscriber(env, 'readerone', 'one@example.com')

        response, sent = self._post(env, subject='')

        assert response.status_code == 200
        assert sent == []

    def test_an_ordinary_account_cannot_open_the_form(self, env):
        ordinary = make_user(env.baseline.instance_local, 'nosy', local=True)
        ordinary.verified = True
        db.session.commit()
        client = env.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(ordinary.id)
            session['_fresh'] = True

        for path in ('/admin/messaging', '/admin/messaging/new', '/admin/newsletter'):
            assert client.get(path).status_code == 302


class TestHidingAnInstanceFromTheChooser:
    """The instance chooser's table has no model, so the instance form reads and writes its `hide` column with SQL.
    Only PieFed instances are in that table.
    """

    @pytest.fixture
    def seeded(self, env):
        piefed = make_instance('chooser.example')
        piefed.software = 'piefed'
        lemmy = make_instance('lemmy.example')
        lemmy.software = 'lemmy'
        db.session.commit()
        db.session.execute(
            db.text('INSERT INTO instance_chooser (domain, hide) VALUES (:d, false)'),
            {'d': piefed.domain})
        db.session.commit()
        env.piefed = piefed
        env.lemmy = lemmy
        return env

    @staticmethod
    def _hide_checkbox_is_ticked(response):
        import re

        tag = re.search(r'<input[^>]*name="hide"[^>]*>',
                        response.get_data(as_text=True))
        assert tag is not None, 'the hide checkbox is not on the page at all'
        return 'checked' in tag.group(0)

    def _hide_flag(self, domain):
        return db.session.execute(
            db.text('SELECT hide FROM instance_chooser WHERE domain = :d'),
            {'d': domain}).scalar_one_or_none()

    def _edit(self, env, instance, **fields):
        data = {'inbox': f'https://{instance.domain}/inbox',
                'csrf_token': csrf(env.app, env.client)}
        data.update(fields)
        return env.client.post(f'/admin/instance/{instance.id}/edit', data=data)

    def test_the_form_shows_the_stored_flag_for_a_piefed_instance(self, seeded):
        db.session.execute(
            db.text('UPDATE instance_chooser SET hide = true WHERE domain = :d'),
            {'d': seeded.piefed.domain})
        db.session.commit()

        response = seeded.client.get(f'/admin/instance/{seeded.piefed.id}/edit')

        assert response.status_code == 200
        # the page has several checkboxes, so this looks at the input tag of one
        assert self._hide_checkbox_is_ticked(response)

        db.session.execute(
            db.text('UPDATE instance_chooser SET hide = false WHERE domain = :d'),
            {'d': seeded.piefed.domain})
        db.session.commit()

        assert not self._hide_checkbox_is_ticked(
            seeded.client.get(f'/admin/instance/{seeded.piefed.id}/edit'))

    def test_saving_the_form_writes_the_flag(self, seeded):
        """The update finds the row by domain, not by the instance's id."""
        response = self._edit(seeded, seeded.piefed, hide='y')

        assert response.status_code == 302
        assert self._hide_flag(seeded.piefed.domain) is True

    def test_clearing_it_writes_false(self, seeded):
        """An unticked checkbox is absent from the form, and must still be written."""
        db.session.execute(
            db.text('UPDATE instance_chooser SET hide = true WHERE domain = :d'),
            {'d': seeded.piefed.domain})
        db.session.commit()

        self._edit(seeded, seeded.piefed)

        assert self._hide_flag(seeded.piefed.domain) is False

    def test_a_non_piefed_instance_is_left_out_of_the_chooser_table(self, seeded):
        """The form has no `hide` field for such an instance, and saving it must still store everything else."""
        response = self._edit(seeded, seeded.lemmy, hide='y', admin_note='a note')

        assert response.status_code == 302
        db.session.expire_all()
        assert db.session.get(Instance, seeded.lemmy.id).admin_note == 'a note'
        assert self._hide_flag(seeded.lemmy.domain) is None
