"""`new_instance_profile_task` in `app/activitypub/util.py`: what this instance learns about a domain it has just heard
of.

The task asks for the domain's actor document, then, if that answered, `/api/v3/site` for its admins, then
`/.well-known/nodeinfo` for its software. Every answer is the remote instance's own and may have any shape. Anything the
task raised would leave the rest of the Instance row unfilled.

The admins an instance names are not filtered by domain. To an actor elsewhere, a role gives power only over the naming
instance's own communities, so naming one gives away only its own authority.
"""
from unittest.mock import patch

import httpx
import pytest
from flask import current_app, g

from app import db
from app.activitypub.util import (find_instance_by_domain,
                                  new_instance_profile,
                                  new_instance_profile_task)
from app.models import Instance, InstanceRole, Site, User
from app.capped_fetch import FETCH_MAX_BYTES
from tests.factories import make_instance, make_user

DOMAIN = 'faraway.test'
ACTOR = f'https://{DOMAIN}/'
SITE = f'https://{DOMAIN}/api/v3/site'
NODEINFO = f'https://{DOMAIN}/.well-known/nodeinfo'
NODE = f'https://{DOMAIN}/nodeinfo/2.0'


def answer(env, actor=None, site=None, nodeinfo=None, node=None):
    """Mock the three (or four) requests the task makes, in order. An answer left out is a 404."""
    env.http.get(ACTOR).mock(return_value=actor if actor is not None
                             else httpx.Response(404))
    env.http.get(SITE).mock(return_value=site if site is not None
                            else httpx.Response(404))
    env.http.get(NODEINFO).mock(return_value=nodeinfo if nodeinfo is not None
                                else httpx.Response(404))
    if node is not None:
        env.http.get(NODE).mock(return_value=node)


def only_the_actor(env, response):
    """For the answers that stop the task before it asks anything else. `http_mock` runs with assert_all_called, so a
    route registered and never requested fails the test.
    """
    env.http.get(ACTOR).mock(return_value=response)


def reload(env):
    db.session.expire_all()
    return db.session.get(Instance, env.instance.id)


def an_application(**extra):
    document = {'type': 'Application', 'inbox': f'https://{DOMAIN}/inbox',
                'outbox': f'https://{DOMAIN}/outbox'}
    document.update(extra)
    return httpx.Response(200, json=document)


def nodeinfo_links(rel='http://nodeinfo.diaspora.software/ns/schema/2.0',
                   href=NODE):
    return httpx.Response(200, json={'links': [{'rel': rel, 'href': href}]})


def software(name='Lemmy', version='0.19.5'):
    return httpx.Response(200, json={'software': {'name': name,
                                                  'version': version}})


class TestLookingAnInstanceUpByName:
    """find_instance_by_domain."""
    def test_by_its_domain(self, ap_new_instance_profile_env):
        assert find_instance_by_domain(DOMAIN) == ap_new_instance_profile_env.instance

    def test_in_any_case_and_with_space_around_it(self, ap_new_instance_profile_env):
        assert find_instance_by_domain(f'  {DOMAIN.upper()} ') == ap_new_instance_profile_env.instance

    def test_a_domain_nobody_here_knows(self, ap_new_instance_profile_env):
        assert find_instance_by_domain('nowhere.test') is None


class TestHowTheLookupIsDispatched:
    """In debug the task runs inline; otherwise it is queued."""
    def test_in_debug_it_runs_here_and_now(self, ap_new_instance_profile_env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DEBUG', True)
        with patch('app.activitypub.util.new_instance_profile_task') as task:
            new_instance_profile(ap_new_instance_profile_env.instance.id)
        task.assert_called_once_with(ap_new_instance_profile_env.instance.id)

    def test_otherwise_it_is_queued_with_a_delay(self, ap_new_instance_profile_env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DEBUG', False)
        with patch('app.activitypub.util.new_instance_profile_task') as task:
            new_instance_profile(ap_new_instance_profile_env.instance.id)
        assert task.apply_async.call_args.kwargs['args'] == (ap_new_instance_profile_env.instance.id,)
        assert 1 <= task.apply_async.call_args.kwargs['countdown'] <= 10

    def test_no_instance_named_at_all(self, ap_new_instance_profile_env):
        with patch('app.activitypub.util.new_instance_profile_task') as task:
            new_instance_profile(None)
        assert task.call_count == 0
        assert task.apply_async.call_count == 0


class TestWhatTheActorDocumentSays:
    """The inbox and outbox, taken from the root actor document or assumed."""
    def test_an_application_names_both_its_boxes(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application())
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        instance = reload(ap_new_instance_profile_env)
        assert instance.inbox == f'https://{DOMAIN}/inbox'
        assert instance.outbox == f'https://{DOMAIN}/outbox'
        assert instance.updated_at is not None

    def test_one_that_names_no_inbox(self, ap_new_instance_profile_env):
        an_application()
        answer(ap_new_instance_profile_env, actor=httpx.Response(200, json={
            'type': 'Application', 'outbox': f'https://{DOMAIN}/outbox'}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_one_that_names_no_outbox(self, ap_new_instance_profile_env):
        """The missing outbox must not stop the task before the software is asked for."""
        answer(ap_new_instance_profile_env, actor=httpx.Response(200, json={
            'type': 'Application', 'inbox': f'https://{DOMAIN}/inbox'}),
               nodeinfo=nodeinfo_links(), node=software())
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        instance = reload(ap_new_instance_profile_env)
        assert instance.inbox == f'https://{DOMAIN}/inbox'
        assert instance.outbox is None
        assert instance.software == 'lemmy'

    @pytest.mark.parametrize('inbox', [
        'https://elsewhere.test/inbox',
        f'https://{DOMAIN}@elsewhere.test/inbox',
        f'https://{DOMAIN}./inbox',
    ], ids=['other-host', 'userinfo', 'trailing-dot'])
    def test_an_inbox_on_another_host_is_not_taken(self, ap_new_instance_profile_env, inbox):
        """A remote actor's inbox is trusted only on its own host. This inbox receives an instance's announces, so a
        peer naming another host's would have them posted there. The instance's own /inbox is assumed instead.
        """
        answer(ap_new_instance_profile_env, actor=an_application(inbox=inbox))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    @pytest.mark.parametrize('inbox', [['https://elsewhere.test/inbox'], {'id': 'x'}, 7, None, ''],
                             ids=['list', 'dict', 'number', 'null', 'empty'])
    def test_an_inbox_that_is_not_a_string_is_not_taken(self, ap_new_instance_profile_env, inbox):
        answer(ap_new_instance_profile_env, actor=an_application(inbox=inbox))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_an_inbox_on_its_own_host_written_differently_is_taken(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(inbox=f'https://{DOMAIN.upper()}:8443/shared'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN.upper()}:8443/shared'

    def test_something_that_is_not_an_application(self, ap_new_instance_profile_env):
        """Most software answers with something else, and its inbox is at /inbox regardless."""
        answer(ap_new_instance_profile_env, actor=httpx.Response(200, json={'type': 'Service'}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_an_answer_that_is_not_json(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=httpx.Response(200, text='<html>hello</html>'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_a_homepage_over_the_default_cap_is_read_as_not_json(self, ap_new_instance_profile_env):
        """The root page is often an HTML homepage, which can pass get_request's default cap. It is fetched under the
        larger PAGE_MAX_BYTES, so it is read (and is not JSON) rather than refused, and the task goes on.
        """
        answer(ap_new_instance_profile_env, actor=httpx.Response(200, text='<html>' + 'x' * FETCH_MAX_BYTES + '</html>'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    @pytest.mark.parametrize('status', [404, 406])
    def test_the_two_statuses_that_still_mean_inbox_is_at_slash_inbox(
            self, ap_new_instance_profile_env, status):
        only_the_actor(ap_new_instance_profile_env, httpx.Response(status))
        ap_new_instance_profile_env.http.get(NODEINFO).mock(return_value=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_a_status_that_means_nothing_is_learned(self, ap_new_instance_profile_env):
        only_the_actor(ap_new_instance_profile_env, httpx.Response(500))
        ap_new_instance_profile_env.http.get(NODEINFO).mock(return_value=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox is None

    def test_a_domain_that_only_answers_over_http(self, ap_new_instance_profile_env):
        ap_new_instance_profile_env.http.get(ACTOR).mock(side_effect=httpx.ConnectError('no tls'))
        ap_new_instance_profile_env.http.get(f'http://{DOMAIN}/').mock(return_value=an_application())
        ap_new_instance_profile_env.http.get(f'http://{DOMAIN}/api/v3/site').mock(
            return_value=httpx.Response(404))
        ap_new_instance_profile_env.http.get(f'http://{DOMAIN}/.well-known/nodeinfo').mock(
            return_value=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox == f'https://{DOMAIN}/inbox'

    def test_a_domain_that_answers_neither_way(self, ap_new_instance_profile_env):
        ap_new_instance_profile_env.http.get(ACTOR).mock(side_effect=httpx.ConnectError('no route'))
        ap_new_instance_profile_env.http.get(f'http://{DOMAIN}/').mock(
            side_effect=httpx.ConnectError('no route'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).inbox is None


class TestWhoTheInstanceSaysItsAdminsAre:
    """The InstanceRole rows made from the site endpoint's list of admins."""
    def an_admin(self, actor_id):
        return {'person': {'actor_id': actor_id}}

    @pytest.fixture
    def their_admin(self, ap_new_instance_profile_env):
        admin = make_user(ap_new_instance_profile_env.instance, 'boss')
        admin.ap_id = f'boss@{DOMAIN}'
        admin.ap_profile_id = f'https://{DOMAIN}/u/boss'
        admin.ap_public_url = f'https://{DOMAIN}/u/boss'
        db.session.commit()
        return admin

    def roles(self, ap_new_instance_profile_env):
        return InstanceRole.query.filter_by(instance_id=ap_new_instance_profile_env.instance.id).all()

    def test_one_they_name_is_recorded(self, ap_new_instance_profile_env, their_admin):
        answer(ap_new_instance_profile_env, actor=an_application(), site=httpx.Response(200, json={
            'admins': [self.an_admin(their_admin.ap_profile_id)]}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert [role.user_id for role in self.roles(ap_new_instance_profile_env)] == [their_admin.id]

    def test_naming_the_same_one_twice_records_one_role(self, ap_new_instance_profile_env,
                                                       their_admin):
        site = httpx.Response(200, json={
            'admins': [self.an_admin(their_admin.ap_profile_id)]})
        answer(ap_new_instance_profile_env, actor=an_application(), site=site)
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        answer(ap_new_instance_profile_env, actor=an_application(), site=httpx.Response(200, json={
            'admins': [self.an_admin(their_admin.ap_profile_id)]}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert len(self.roles(ap_new_instance_profile_env)) == 1

    def test_one_they_have_stopped_naming_loses_the_role(self, ap_new_instance_profile_env,
                                                        their_admin):
        db.session.add(InstanceRole(instance_id=ap_new_instance_profile_env.instance.id,
                                    user_id=their_admin.id, role='admin'))
        db.session.commit()
        answer(ap_new_instance_profile_env, actor=an_application(),
               site=httpx.Response(200, json={'admins': []}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_an_entry_with_no_person(self, ap_new_instance_profile_env, their_admin):
        answer(ap_new_instance_profile_env, actor=an_application(), site=httpx.Response(200, json={
            'admins': [{'name': 'nobody'},
                       self.an_admin(their_admin.ap_profile_id)]}),
               nodeinfo=nodeinfo_links(), node=software())
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert [role.user_id for role in self.roles(ap_new_instance_profile_env)] == [their_admin.id]
        assert reload(ap_new_instance_profile_env).software == 'lemmy'

    @pytest.mark.parametrize('entry', [
        'a string', None, {'person': 'a string'}, {'person': {}},
        {'person': {'actor_id': ''}}, {'person': {'actor_id': None}},
    ])
    def test_every_other_shape_an_entry_can_take(self, ap_new_instance_profile_env, entry):
        answer(ap_new_instance_profile_env, actor=an_application(),
               site=httpx.Response(200, json={'admins': [entry]}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_an_actor_this_instance_cannot_resolve(self, ap_new_instance_profile_env):
        with patch('app.activitypub.util.find_actor_or_create',
                   return_value=None):
            answer(ap_new_instance_profile_env, actor=an_application(),
                   site=httpx.Response(200, json={
                       'admins': [self.an_admin(f'https://{DOMAIN}/u/ghost')]}))
            new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_a_site_endpoint_that_names_no_admins_at_all(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(),
               site=httpx.Response(200, json={'site_view': {}}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_one_that_answers_something_that_is_not_json(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(),
               site=httpx.Response(200, text='<html>no api here</html>'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_one_that_is_not_there(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(), site=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []

    def test_one_that_cannot_be_reached(self, ap_new_instance_profile_env):
        ap_new_instance_profile_env.http.get(ACTOR).mock(return_value=an_application())
        ap_new_instance_profile_env.http.get(SITE).mock(side_effect=httpx.ConnectError('no route'))
        ap_new_instance_profile_env.http.get(NODEINFO).mock(return_value=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert self.roles(ap_new_instance_profile_env) == []


class TestWhatSoftwareTheInstanceRuns:
    """The software and version, read through nodeinfo's two documents."""
    def test_it_is_read_from_nodeinfo(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(), nodeinfo=nodeinfo_links(),
               node=software('Lemmy', '0.19.5'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        instance = reload(ap_new_instance_profile_env)
        assert instance.software == 'lemmy'
        assert instance.version == '0.19.5'
        assert instance.nodeinfo_href == NODE

    @pytest.mark.parametrize('rel', [
        'http://nodeinfo.diaspora.software/ns/schema/2.0',
        'https://nodeinfo.diaspora.software/ns/schema/2.0',
        'http://nodeinfo.diaspora.software/ns/schema/2.1',
    ])
    def test_each_schema_this_instance_accepts(self, ap_new_instance_profile_env, rel):
        answer(ap_new_instance_profile_env, actor=an_application(), nodeinfo=nodeinfo_links(rel=rel),
               node=software())
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == 'lemmy'

    def test_a_schema_it_does_not_know_is_not_even_fetched(self, ap_new_instance_profile_env):
        """The witness is a request that is NOT made, and `http_mock` fails a route that was registered and never
        called. So `get_request` is patched instead.
        """
        asked = []

        def record(url, *args, **kwargs):
            asked.append(url)
            if url == ACTOR:
                return an_application()
            if url == SITE:
                return httpx.Response(404)
            if url == NODEINFO:
                return nodeinfo_links(
                    rel='http://nodeinfo.diaspora.software/ns/schema/1.0')
            return software()

        with patch('app.activitypub.util.get_request', side_effect=record):
            new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert NODE not in asked
        assert reload(ap_new_instance_profile_env).software == ''

    def test_a_link_that_is_not_an_object(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(),
               nodeinfo=httpx.Response(200, json={'links': ['a string']}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_nodeinfo_that_names_no_software(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(), nodeinfo=nodeinfo_links(),
               node=httpx.Response(200, json={'version': '2.0'}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_nodeinfo_that_is_not_there(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(), nodeinfo=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_the_second_document_that_is_not_there(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(), nodeinfo=nodeinfo_links(),
               node=httpx.Response(404))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_nodeinfo_that_cannot_be_reached(self, ap_new_instance_profile_env):
        ap_new_instance_profile_env.http.get(ACTOR).mock(return_value=an_application())
        ap_new_instance_profile_env.http.get(SITE).mock(return_value=httpx.Response(404))
        ap_new_instance_profile_env.http.get(NODEINFO).mock(
            side_effect=httpx.ConnectError('no route'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_the_second_document_being_unreachable(self, ap_new_instance_profile_env):
        ap_new_instance_profile_env.http.get(ACTOR).mock(return_value=an_application())
        ap_new_instance_profile_env.http.get(SITE).mock(return_value=httpx.Response(404))
        ap_new_instance_profile_env.http.get(NODEINFO).mock(return_value=nodeinfo_links())
        ap_new_instance_profile_env.http.get(NODE).mock(side_effect=httpx.ConnectError('no route'))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''

    def test_nodeinfo_with_no_links_at_all(self, ap_new_instance_profile_env):
        answer(ap_new_instance_profile_env, actor=an_application(),
               nodeinfo=httpx.Response(200, json={}))
        new_instance_profile_task(ap_new_instance_profile_env.instance.id)
        assert reload(ap_new_instance_profile_env).software == ''
