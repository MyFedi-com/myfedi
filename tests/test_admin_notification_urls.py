"""The links in AI-detection admin notifications go by account id, and an old `/u/<name>` link is resolved when
followed.

A bare name means a different account on each domain, so an admin following `/u/<name>` from another domain would reach
a namesake."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import current_app

from app import db
from app.constants import NOTIF_REPORT
from app.local_names import notification_href
from app.models import Notification, PostReply
from app.utils import utcnow
from tests.conftest import forget_login
from tests.factories import make_post
from tests.test_models_post_new_branches import new
from tests.test_models_post_reply_new import a_reply
from tests.two_domains import primary_request, onion_request

pytestmark = pytest.mark.usefixtures('site')

THREE_AI = [json.dumps({'detection': 'ai'})] * 3


def verdict():
    """The AI detector's answer: sure enough to count as AI."""
    return MagicMock(status_code=200, json=lambda: {'confidence': 0.9, 'detection_result': 'ai'})


def test_an_em_dash_report_stores_the_accounts_id(models_post_reply_new_env):
    models_post_reply_new_env.replier.created = utcnow()
    db.session.commit()
    with patch('app.shared.new_content.notify_admin') as notify:
        a_reply(models_post_reply_new_env, body='a reply — with an em dash')
    assert notify.call_args.args[1] == f'/user/{models_post_reply_new_env.replier.id}'


def test_the_ban_after_ai_replies_stores_the_accounts_id(models_post_reply_new_env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/check')
    models_post_reply_new_env.replier.created = utcnow()
    db.session.commit()
    with patch('app.shared.new_content.get_request', return_value=verdict()), \
            patch('app.shared.new_content.recent_ai_detections', return_value=THREE_AI), \
            patch('app.shared.new_content.notify_admin') as notify:
        a_reply(models_post_reply_new_env, body='x' * 300)
    assert notify.call_args.args[1] == f'/user/{models_post_reply_new_env.replier.id}'


def test_the_ban_after_ai_posts_stores_the_accounts_id(models_post_new_branches_env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/check')
    models_post_new_branches_env.author.created = utcnow()
    db.session.commit()
    with patch('app.shared.new_content.get_request', return_value=verdict()), \
            patch('app.shared.new_content.recent_ai_detections', return_value=THREE_AI), \
            patch('app.shared.new_content.notify_admin') as notify:
        new(models_post_new_branches_env, content='x' * 300)
    assert notify.call_args.args[1] == f'/user/{models_post_new_branches_env.author.id}'


ONE_AI_IN_THREE = [json.dumps({'detection': answer}) for answer in ('ai', 'human', 'human')]


def test_replies_mostly_written_by_a_person_bring_no_ban(models_post_reply_new_env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/check')
    replier = models_post_reply_new_env.replier
    replier.created = utcnow()
    db.session.commit()
    with patch('app.shared.new_content.get_request', return_value=verdict()), \
            patch('app.shared.new_content.recent_ai_detections', return_value=ONE_AI_IN_THREE) as recent, \
            patch('app.shared.new_content.notify_admin') as notify:
        a_reply(models_post_reply_new_env, body='x' * 300)
    recent.assert_called_once()
    notify.assert_not_called()
    assert not replier.banned


def test_an_unsure_verdict_on_a_reply_is_not_counted(models_post_reply_new_env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/check')
    models_post_reply_new_env.replier.created = utcnow()
    db.session.commit()
    unsure = MagicMock(status_code=200, json=lambda: {'confidence': 0.8, 'detection_result': 'ai'})
    with patch('app.shared.new_content.get_request', return_value=unsure) as asked, \
            patch('app.shared.new_content.recent_ai_detections') as recent:
        a_reply(models_post_reply_new_env, body='x' * 300)
    asked.assert_called_once()
    recent.assert_not_called()


def test_posts_mostly_written_by_a_person_bring_no_ban(models_post_new_branches_env, monkeypatch):
    monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT', 'https://ai.example/check')
    author = models_post_new_branches_env.author
    author.created = utcnow()
    db.session.commit()
    with patch('app.shared.new_content.get_request', return_value=verdict()), \
            patch('app.shared.new_content.recent_ai_detections', return_value=ONE_AI_IN_THREE) as recent, \
            patch('app.shared.new_content.notify_admin') as notify:
        new(models_post_new_branches_env, content='x' * 300)
    recent.assert_called_once()
    notify.assert_not_called()
    assert not author.banned


@pytest.fixture
def bobs(two_domains):
    """Two accounts named bob, one on the default domain and one on the onion."""
    first, onion = two_domains.domains
    return SimpleNamespace(first=two_domains.local_user('bob', first), onion=two_domains.local_user('bob', onion))


def row(url, targets=None):
    return Notification(title='t', url=url, notif_type=NOTIF_REPORT, targets=targets)


def test_an_old_bare_url_resolves_to_the_default_domains_account(app, bobs):
    with onion_request(app):
        assert notification_href(row('/u/bob')) == f'/user/{bobs.first.id}'


def test_an_old_url_resolves_by_the_suspect_id_in_its_targets_first(app, bobs):
    with primary_request(app):
        assert notification_href(row('/u/bob', {'suspect_user_id': bobs.onion.id})) == f'/user/{bobs.onion.id}'


def test_an_old_url_with_a_domain_resolves_to_that_domains_account(app, bobs):
    with primary_request(app):
        assert notification_href(row('/u/bob@abc.onion')) == f'/user/{bobs.onion.id}'


def test_an_old_url_that_names_nothing_has_no_href(app, bobs):
    with primary_request(app):
        assert notification_href(row('/u/ghost')) is None


def test_an_admin_following_the_onion_bobs_notification_reaches_the_onion_bob(app, bobs):
    admin = bobs.first
    notification = Notification(title='t', url=f'/user/{bobs.onion.id}', user_id=admin.id, notif_type=NOTIF_REPORT)
    db.session.add(notification)
    db.session.commit()
    client = app.test_client()
    with client.session_transaction(base_url='http://abc.onion') as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    response = client.get(f'/notification/{notification.id}/goto', base_url='http://abc.onion')
    assert response.headers['Location'].endswith(f'/user/{bobs.onion.id}')
    # Off the onion its account is not named: the link answers 404, with no Location to give it away.
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
    forget_login()
    response = client.get(f'/notification/{notification.id}/goto')
    assert response.status_code == 404 and 'Location' not in response.headers
