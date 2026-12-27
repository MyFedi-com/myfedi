"""Features that came with PieFed v1.7.17: topic export and import, a member's shorter page length on two admin
listings, the Vary header of static files, and the `get_event_start` Jinja global.

`admin_topics_import`'s "No file uploaded" branch is not tested: the form's DataRequired refuses an empty upload first.
"""
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import meteorjson as orjson
import pytest
from flask import Response, g

from app import db
from app.admin.util import (create_topic_and_children, process_topic_communities,
                            serialize_topic_tree)
from app.constants import POST_TYPE_EVENT
from app.models import Community, CommunityMember, Event, Site, Topic
from app.utils import get_event_start, topic_tree
from tests.factories import (COMMUNITY_ADMINISTRATION, grant_permissions, grant_permission, make_community, make_community_member,
                             make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    """A signed-in admin who may manage communities and users, with the client, a CSRF token and the baseline rows."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    admin = make_user(api_baseline.instance_local, 'upstreamadmin', local=True)
    admin.verified = True
    admin.private_key = 'x'
    db.session.commit()
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
    grant_permission(admin, 'administer all users')
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(admin.id)
        session['_fresh'] = True
        session['csrf_token'] = raw
    return SimpleNamespace(app=app, client=client, token=token, admin=admin,
                           baseline=api_baseline)


@pytest.fixture
def debug_mode(app):
    """`app.debug` on for one test: the code then runs its tasks inline rather than queueing them."""
    previous = app.debug
    app.debug = True
    yield
    app.debug = previous


def a_topic(name, machine_name, parent_id=None, countries=None):
    topic = Topic(name=name, machine_name=machine_name, num_communities=0,
                  parent_id=parent_id, show_posts_in_children=False,
                  countries=countries if countries is not None else [])
    db.session.add(topic)
    db.session.commit()
    return topic


class TestSerialisingTheTopicTree:
    """What an export holds for each topic."""

    def test_a_parent_carries_its_child(self, env):
        parent = a_topic('Music', 'music', countries=['gb'])
        a_topic('Jazz', 'jazz', parent_id=parent.id)

        data = serialize_topic_tree(topic_tree())

        assert len(data) == 1
        assert data[0]['machine_name'] == 'music'
        assert data[0]['countries'] == ['gb']
        assert [child['machine_name'] for child in data[0]['children']] == ['jazz']
        assert data[0]['children'][0]['parent_id'] == parent.id

    def test_no_countries_is_an_empty_list(self, env):
        topic = a_topic('Music', 'music')
        topic.countries = None
        db.session.commit()

        assert serialize_topic_tree(topic_tree())[0]['countries'] == []

    def test_only_public_communities_are_exported(self, env):
        topic = a_topic('Music', 'music')
        public = make_community('publicmusic')
        local_only = make_community('localmusic')
        private = make_community('privatemusic')
        local_only.local_only = True
        private.private = True
        for community in (public, local_only, private):
            community.topic_id = topic.id
        db.session.commit()

        communities = serialize_topic_tree(topic_tree())[0]['communities']

        assert communities == [public.lemmy_link()]


class TestExport:
    """The download itself."""

    def test_it_is_a_json_download(self, env):
        a_topic('Music', 'music')

        response = env.client.get('/admin/topics/export')

        assert response.status_code == 200
        assert response.mimetype == 'application/json'
        assert 'attachment' in response.headers['Content-Disposition']
        assert '_topics.json' in response.headers['Content-Disposition']
        assert orjson.loads(response.data)[0]['machine_name'] == 'music'


class TestCreatingImportedTopics:
    """`create_topic_and_children`, which makes the rows and leaves the communities to a task."""

    def test_a_topic_and_its_children(self, env):
        data = {'machine_name': 'music', 'name': 'Music', 'countries': ['gb'],
                'show_posts_in_children': True,
                'children': [{'machine_name': 'jazz', 'name': 'Jazz'}]}

        with patch('app.admin.util.process_topic_communities') as task:
            create_topic_and_children(data, None)

        music = Topic.query.filter_by(machine_name='music').one()
        jazz = Topic.query.filter_by(machine_name='jazz').one()
        assert music.parent_id is None
        assert music.countries == ['gb']
        assert music.show_posts_in_children is True
        assert jazz.parent_id == music.id
        assert jazz.countries == []
        assert task.delay.call_count == 2

    def test_debug_runs_the_community_work_inline(self, env, debug_mode):
        data = {'machine_name': 'music', 'name': 'Music'}

        with patch('app.admin.util.process_topic_communities') as task:
            create_topic_and_children(data, None)

        task.assert_called_once()
        task.delay.assert_not_called()


class TestAddingImportedCommunitiesToATopic:
    """`process_topic_communities`, which looks up each community, joins user 1 to it and files it under the topic."""

    def test_no_communities_is_nothing_to_do(self, env):
        topic = a_topic('Music', 'music')

        with patch('app.admin.util.search_for_community') as search:
            process_topic_communities({'communities': []}, topic.id)

        search.assert_not_called()

    def test_a_known_community_is_joined_and_assigned(self, env):
        topic = a_topic('Music', 'music')
        community = make_community('jazz')
        db.session.commit()

        # The task looks this up inside its own session, so the double must fetch the row there: a row of the test's
        # session would not be committed.
        with patch('app.admin.util.search_for_community',
                   side_effect=lambda link, retry=False: db.session.get(Community, community.id)), \
                patch('app.admin.util.do_subscribe') as subscribe:
            process_topic_communities({'communities': ['jazz@elsewhere.example']}, topic.id)

        subscribe.delay.assert_called_once_with(community.ap_id, 1, admin_preload=True)
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).num_communities == 1
        assert db.session.get(Community, community.id).topic_id == topic.id

    def test_debug_subscribes_inline(self, env, debug_mode):
        topic = a_topic('Music', 'music')
        community = make_community('jazz')
        db.session.commit()

        with patch('app.admin.util.search_for_community', return_value=community), \
                patch('app.admin.util.do_subscribe') as subscribe:
            process_topic_communities({'communities': ['jazz@elsewhere.example']}, topic.id)

        subscribe.assert_called_once_with(community.ap_id, 1, admin_preload=True)
        subscribe.delay.assert_not_called()

    def test_a_community_user_1_already_joined_is_not_joined_again(self, env):
        topic = a_topic('Music', 'music')
        community = make_community('jazz')
        db.session.commit()
        make_community_member(env.baseline.user1, community)
        assert CommunityMember.query.filter_by(community_id=community.id, user_id=1).first()

        with patch('app.admin.util.search_for_community', return_value=community), \
                patch('app.admin.util.do_subscribe') as subscribe:
            process_topic_communities({'communities': ['jazz@elsewhere.example']}, topic.id)

        subscribe.assert_not_called()
        subscribe.delay.assert_not_called()
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).num_communities == 1

    def test_a_community_that_cannot_be_found_is_skipped(self, env):
        topic = a_topic('Music', 'music')

        with patch('app.admin.util.search_for_community', return_value=None), \
                patch('app.admin.util.do_subscribe') as subscribe:
            process_topic_communities({'communities': ['gone@elsewhere.example']}, topic.id)

        subscribe.assert_not_called()
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).num_communities == 0

    def test_a_lookup_that_raises_is_treated_as_not_found(self, env):
        topic = a_topic('Music', 'music')

        with patch('app.admin.util.search_for_community', side_effect=RuntimeError('down')), \
                patch('app.admin.util.do_subscribe') as subscribe:
            process_topic_communities({'communities': ['down@elsewhere.example']}, topic.id)

        subscribe.assert_not_called()

    def test_a_failure_after_the_lookup_is_rolled_back_and_raised(self, env):
        topic = a_topic('Music', 'music')
        community = make_community('jazz')
        db.session.commit()

        with patch('app.admin.util.search_for_community', return_value=community), \
                patch('app.admin.util.do_subscribe', MagicMock(delay=MagicMock(side_effect=RuntimeError('queue down')))):
            with pytest.raises(RuntimeError, match='queue down'):
                process_topic_communities({'communities': ['jazz@elsewhere.example']}, topic.id)


class TestImport:
    """The admin's import form."""

    def upload(self, env, content):
        return env.client.post('/admin/topics/import', data={
            'csrf_token': env.token,
            'import_file': (BytesIO(content), 'topics.json'),
            'import_submit': 'Import'}, content_type='multipart/form-data')

    def test_the_form(self, env):
        assert env.client.get('/admin/topics/import').status_code == 200

    def test_an_export_is_imported(self, env):
        content = orjson.dumps([{'machine_name': 'music', 'name': 'Music',
                                 'children': [{'machine_name': 'jazz', 'name': 'Jazz'}]}])

        with patch('app.admin.util.process_topic_communities'):
            response = self.upload(env, content)

        assert response.status_code == 302
        assert response.headers['Location'].endswith('/admin/topics')
        assert Topic.query.filter_by(machine_name='jazz').one().parent_id == \
            Topic.query.filter_by(machine_name='music').one().id

    def test_a_file_that_is_not_json_is_reported(self, env):
        response = self.upload(env, b'not json')

        assert response.status_code == 200
        assert Topic.query.count() == 0

    def test_debug_lets_the_error_through(self, env, debug_mode):
        with pytest.raises(orjson.JSONDecodeError):
            self.upload(env, b'not json')


class TestAShorterPageLength:
    """Both listings show 500 rows unless the member's own page length is shorter."""

    def test_the_community_list_uses_it(self, env):
        env.admin.page_length = 1
        for name in ('first', 'second'):
            make_community(name)
        db.session.commit()

        response = env.client.get('/admin/communities')

        assert response.status_code == 200
        assert b'page=2' in response.data

    def test_the_user_list_uses_it(self, env):
        env.admin.page_length = 1
        db.session.commit()

        response = env.client.get('/admin/users')

        assert response.status_code == 200
        assert b'page=2' in response.data


def after_request_for(app, path, vary):
    """The answer of app/request_hooks.py's after_request alone, so that no other hook changes its Vary. The response is
    a stylesheet because that hook adds Vary members back for text/html.
    """
    hook = next(func for func in app.after_request_funcs[None]
                if func.__module__ == 'app.request_hooks' and func.__name__ == 'after_request')
    response = Response('x', mimetype='text/css')
    response.headers['Vary'] = vary
    with app.test_request_context(path):
        return hook(response)


class TestStaticVary:
    """Static files vary on Accept-Encoding alone, so that a shared cache can keep one copy."""

    def test_only_accept_encoding_is_kept(self, app, db_session):
        response = after_request_for(app, '/static/styles.css', 'Cookie, Accept-Encoding, Accept-Language')
        assert response.headers['Vary'] == 'Accept-Encoding'

    def test_vary_without_accept_encoding_is_removed(self, app, db_session):
        response = after_request_for(app, '/static/styles.css', 'Cookie')
        assert 'Vary' not in response.headers

    def test_the_manifest_keeps_its_own_headers(self, app, db_session):
        response = after_request_for(app, '/static/manifest.json', 'User-Agent')
        assert response.headers['Vary'] == 'User-Agent'
        assert 'immutable' not in response.headers.get('Cache-Control', '')


class TestGetEventStart:
    """The start of an event post, or None."""

    def event_post(self, env, start):
        community = make_community('events')
        post = make_post(community, env.baseline.user1, 'https://test.piefed.local/post/event')
        post.type = POST_TYPE_EVENT
        db.session.add(Event(post_id=post.id, start=start))
        db.session.commit()
        return post

    def test_an_event_answers_its_start(self, env):
        start = datetime(2026, 10, 1, 18, 0)
        assert get_event_start(self.event_post(env, start).id) == start

    def test_an_event_with_no_start(self, env):
        assert get_event_start(self.event_post(env, None).id) is None

    def test_a_post_that_is_not_an_event(self, env):
        community = make_community('notevents')
        post = make_post(community, env.baseline.user1, 'https://test.piefed.local/post/plain')
        assert get_event_start(post.id) is None

    def test_a_post_that_does_not_exist(self, env):
        assert get_event_start(999999) is None
