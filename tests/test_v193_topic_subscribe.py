"""v1.9.3's topic notifications: app/shared/topic.py's subscribe_topic, for the web (a toggle) and the alpha API
(PUT /topic/subscribe, app/api/alpha/utils/topic.py)."""
from types import SimpleNamespace

import pytest
from flask import current_app, g
from werkzeug.exceptions import NotFound

from app import db
from app.constants import NOTIF_TOPIC, SRC_API, SRC_WEB
from app.models import NotificationSubscription, Site, Topic
from app.shared.topic import subscribe_topic
from tests.factories import bearer, web_ctx

TOO_BIG = 2 ** 31


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """A topic, a member and a client, with the alpha API on."""
    g.admin_ids = [api_baseline.user1.id]
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    topic = Topic(name='Science', machine_name='science', num_communities=0)
    db.session.add(topic)
    db.session.commit()
    return SimpleNamespace(client=app.test_client(), me=api_baseline.user2, topic=topic)


def subscriptions(env):
    return NotificationSubscription.query.filter_by(user_id=env.me.id, entity_id=env.topic.id, type=NOTIF_TOPIC).all()


def put(env, **body):
    return env.client.put('/api/alpha/topic/subscribe', headers={'Authorization': bearer(env.me)}, json=body)


def test_subscribing_and_unsubscribing_over_the_api(env):
    response = put(env, topic_id=env.topic.id, subscribe=True)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body['id'], body['name'], body['title'], body['activity_alert']) == (env.topic.id, 'science', 'Science', True)
    (subscription,) = subscriptions(env)
    assert subscription.name == 'Science'

    again = put(env, topic_id=env.topic.id, subscribe=True)
    assert again.status_code == 400
    assert again.get_json()['message'] == 'A subscription for this topic already existed.'

    assert put(env, topic_id=env.topic.id, subscribe=False).status_code == 200
    assert subscriptions(env) == []
    missing = put(env, topic_id=env.topic.id, subscribe=False)
    assert missing.status_code == 400
    assert missing.get_json()['message'] == 'A subscription for this topic did not exist.'


@pytest.mark.parametrize('topic_id', [999999, 0, TOO_BIG])
def test_a_topic_nobody_holds(env, topic_id):
    response = put(env, topic_id=topic_id, subscribe=True)
    assert response.status_code == 400
    assert response.get_json()['message'] == 'topic not found'


def test_the_api_needs_an_account(env):
    response = env.client.put('/api/alpha/topic/subscribe', json={'topic_id': env.topic.id, 'subscribe': True})
    assert response.status_code == 401
    assert subscriptions(env) == []


def test_on_the_web_each_call_toggles_and_renders_the_bell(app, env):
    with web_ctx(app, env.me):
        html = subscribe_topic(env.topic.id, None, SRC_WEB).get_data(as_text=True)
        assert 'fe-bell' in html and len(subscriptions(env)) == 1
        html = subscribe_topic(env.topic.id, True, SRC_WEB).get_data(as_text=True)   # the web toggles, whatever asked
        assert 'fe-no-bell' in html and subscriptions(env) == []


def test_on_the_web_a_topic_nobody_holds_is_404(app, env):
    with web_ctx(app, env.me), pytest.raises(NotFound):
        subscribe_topic(999999, True, SRC_WEB)
    with web_ctx(app, env.me), pytest.raises(NotFound):
        subscribe_topic('1', True, SRC_WEB)   # an id that is no whole number names nothing


def test_the_api_arm_answers_with_the_callers_id(app, env):
    assert subscribe_topic(env.topic.id, True, SRC_API, bearer(env.me)) == env.me.id
