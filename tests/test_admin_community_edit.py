"""`admin_community_edit`: the GET that fills the form in, and the POST that saves it.

A setting that the POST writes and the GET does not fill in is reset by editing anything else on the page, because an
unfilled field posts back its default. So the two sets of fields are compared over the function's source, which covers
future fields too. A failed validation re-renders the page with a 200, so every POST here asserts the 302.
"""
import ast
import inspect

import pytest
from flask import g

from sqlalchemy import text

from app import db
from app.models import Community, Language, Site, Topic
from tests.factories import make_community

# What EditCommunityForm holds besides data fields: two file inputs, read from `request.files`, three lists of choices
# and the button.
NOT_DATA_FIELDS = {'icon_file', 'banner_file', 'downvote_accept_modes', 'options',
                   'layouts', 'submit',
                   # a method on the class, not a field
                   'validate'}


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = [api_baseline.user1.id]
    site = db.session.get(Site, 1)
    site.private_instance = False
    site.enable_nsfw = True
    site.enable_nsfl = True
    g.site = site
    for code, name in (('en', 'English'), ('und', 'Undetermined')):
        if Language.query.filter(Language.code == code).first() is None:
            db.session.add(Language(code=code, name=name))
    db.session.commit()
    community = make_community('probeland')
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(api_baseline.user1.id)
        session['_fresh'] = True
    return SimpleNamespace(app=app, client=client, community=community,
                           baseline=api_baseline)


def csrf(app, client):
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf
    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def _payload(app, client, community, **overrides):
    """The least the form validates with, plus whatever a test names. `topic` takes -1 for "no topic", not 0."""
    data = {'csrf_token': csrf(app, client),
            'url': community.name, 'title': community.title or 'A Title',
            'description': '', 'rules': '', 'content_retention': -1,
            'topic': -1, 'default_layout': '', 'posting_warning': '',
            'downvote_accept_mode': 0}
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def _edit(env, community=None, **overrides):
    community = community if community is not None else env.community
    return env.client.post(f'/admin/community/{community.id}/edit',
                           data=_payload(env.app, env.client, community,
                                         **overrides))


def _captured_form(env, community=None, monkeypatch=None):
    """The form object the GET handed to the template."""
    community = community if community is not None else env.community
    captured = {}

    def fake_render(template, **kwargs):
        captured.update(kwargs)
        return 'rendered'

    from unittest import mock
    with mock.patch('app.admin.routes.render_template', side_effect=fake_render):
        response = env.client.get(f'/admin/community/{community.id}/edit')
    assert response.status_code == 200
    return captured['form']


def _round_trip_sets():
    """(written, prefilled) form-field names, read out of the function itself."""
    from app.admin import routes

    tree = ast.parse(inspect.getsource(routes))
    target = next(node for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef)
                  and node.name == 'admin_community_edit')
    written, prefilled = set(), set()
    for node in ast.walk(target):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        assigned = node.targets[0]
        if not isinstance(assigned, ast.Attribute):
            continue
        if (assigned.attr == 'data'
                and isinstance(assigned.value, ast.Attribute)
                and isinstance(assigned.value.value, ast.Name)
                and assigned.value.value.id == 'form'):
            prefilled.add(assigned.value.attr)
            continue
        if isinstance(assigned.value, ast.Name) and assigned.value.id == 'community':
            for sub in ast.walk(node.value):
                if (isinstance(sub, ast.Attribute) and sub.attr == 'data'
                        and isinstance(sub.value, ast.Attribute)
                        and isinstance(sub.value.value, ast.Name)
                        and sub.value.value.id == 'form'):
                    written.add(sub.value.attr)
    return written, prefilled


def test_the_round_trip_is_complete():
    """Every field the POST writes is filled in on GET, and the other way round. `languages` is added by name, because
    it is written by a DELETE and an append; test_the_languages_round_trip_too covers it."""
    written, prefilled = _round_trip_sets()
    written.add('languages')

    assert written == prefilled


def test_every_data_field_on_the_form_is_part_of_the_round_trip():
    """A field that the form declares and the route never reads would be a control that does nothing."""
    from app.admin.forms import EditCommunityForm

    declared = {name for name in vars(EditCommunityForm)
                if not name.startswith('_')} - NOT_DATA_FIELDS
    written, _ = _round_trip_sets()
    written.add('languages')

    assert declared - written == set()


class TestThePreFill:
    """The form the GET hands to the template."""

    def test_every_field_arrives_holding_the_communitys_own_value(self, env):
        """Each value is set to something other than its default first, so a default or a wrong column would show."""
        community = env.community
        topic = Topic(name='Fediverse', machine_name='fediverse',
                      num_communities=1)
        db.session.add(topic)
        db.session.commit()
        community.title = 'A Distinct Title'
        community.description = 'a description'
        community.rules = 'be kind'
        community.nsfw = True
        community.ai_generated = True
        community.banned = True
        community.local_only = True
        community.restricted_to_mods = True
        community.new_mods_wanted = True
        community.show_popular = False
        community.show_all = False
        community.low_quality = True
        community.content_retention = 30
        community.topic_id = topic.id
        community.default_layout = 'masonry'
        community.posting_warning = 'mind the rules'
        community.ignore_remote_language = True
        community.ignore_remote_gen_ai = True
        community.always_translate = True
        community.can_be_archived = False
        community.downvote_accept_mode = 2
        db.session.commit()

        form = _captured_form(env)

        assert form.url.data == community.name
        assert form.title.data == 'A Distinct Title'
        assert form.description.data == 'a description'
        assert form.rules.data == 'be kind'
        assert form.nsfw.data is True
        assert form.ai_generated.data is True
        assert form.banned.data is True
        assert form.local_only.data is True
        assert form.restricted_to_mods.data is True
        assert form.new_mods_wanted.data is True
        assert form.show_popular.data is False
        assert form.show_all.data is False
        assert form.low_quality.data is True
        assert form.content_retention.data == 30
        assert form.topic.data == topic.id
        assert form.default_layout.data == 'masonry'
        assert form.posting_warning.data == 'mind the rules'
        assert form.ignore_remote_language.data is True
        assert form.ignore_remote_gen_ai.data is True
        assert form.always_translate.data is True
        assert form.can_be_archived.data is False
        assert form.downvote_accept_mode.data == 2

    def test_no_topic_is_none_rather_than_zero(self, env):
        """The choices use -1 for "no topic", so None leaves the select unchosen; 0 would match no choice."""
        assert env.community.topic_id is None

        assert _captured_form(env).topic.data is None

    def test_the_languages_arrive_as_the_ids_the_community_holds(self, env):
        english = Language.query.filter(Language.code == 'en').one()
        env.community.languages.append(english)
        db.session.commit()

        assert _captured_form(env).languages.data == [english.id]

    def test_a_remote_community_says_its_settings_will_be_overwritten(self, env):
        """The server that publishes the community will overwrite what the admin saves."""
        from flask import get_flashed_messages
        remote = make_community('books', host='remote.example')
        # `is_local()` is True for any community without an `ap_id`, whatever its host.
        remote.ap_id = 'books@remote.example'
        db.session.commit()
        assert remote.is_local() is False

        with env.client:
            _captured_form(env, remote)
            messages = get_flashed_messages()

        assert any('remote community' in message for message in messages)

    def test_a_local_community_is_not_warned(self, env):
        from flask import get_flashed_messages

        with env.client:
            _captured_form(env)
            messages = get_flashed_messages()

        assert messages == []

    def test_a_community_nobody_holds_is_a_404(self, env):
        assert env.client.get('/admin/community/999999/edit').status_code == 404


class TestTheSaveHalf:
    """What the POST stores, for what the comparison over the source cannot see."""

    def test_the_languages_round_trip_too(self, env):
        """`und` is always added, so that posts with no language are still accepted."""
        english = Language.query.filter(Language.code == 'en').one()
        undetermined = Language.query.filter(Language.code == 'und').one()

        response = _edit(env, languages=[str(english.id)])

        assert response.status_code == 302
        assert sorted(language.id for language in env.community.languages) == \
            sorted([english.id, undetermined.id])

    def test_saving_replaces_the_languages_rather_than_adding_to_them(self, env):
        """Without the DELETE every save would add to the list, and `und`, which each save adds, would be there
        twice."""
        english = Language.query.filter(Language.code == 'en').one()
        undetermined = Language.query.filter(Language.code == 'und').one()
        env.community.languages.append(english)
        env.community.languages.append(undetermined)
        db.session.commit()

        response = _edit(env, languages=[str(english.id)])

        assert response.status_code == 302
        assert sorted(language.id for language in env.community.languages) == \
            sorted([english.id, undetermined.id])

    def test_a_setting_survives_a_save_that_does_not_mention_it(self, env):
        """The whole round trip: read the page, post it back unchanged, and every setting is what it was."""
        env.community.nsfw = True
        env.community.low_quality = True
        env.community.always_translate = True
        env.community.posting_warning = 'mind the rules'
        db.session.commit()

        form = _captured_form(env)
        response = _edit(env, nsfw='y' if form.nsfw.data else None,
                         low_quality='y' if form.low_quality.data else None,
                         always_translate='y' if form.always_translate.data else None,
                         posting_warning=form.posting_warning.data)

        assert response.status_code == 302
        assert env.community.nsfw is True
        assert env.community.low_quality is True
        assert env.community.always_translate is True
        assert env.community.posting_warning == 'mind the rules'


class TestTheTopicCounts:
    """`num_communities` of the topics a save moves a community between."""

    def _topic(self, name, count=0):
        topic = Topic(name=name.title(), machine_name=name,
                      num_communities=count)
        db.session.add(topic)
        db.session.commit()
        return topic

    def test_moving_a_community_recounts_both_topics(self, env):
        """Each count is taken from the table, not incremented, so one that had drifted is corrected."""
        old = self._topic('fediverse', count=99)
        new = self._topic('microblogging', count=0)
        env.community.topic_id = old.id
        db.session.commit()

        assert _edit(env, topic=new.id).status_code == 302

        assert env.community.topic_id == new.id
        assert db.session.get(Topic, new.id).num_communities == 1
        assert db.session.get(Topic, old.id).num_communities == 0

    def test_clearing_the_topic_recounts_the_one_it_left(self, env):
        old = self._topic('fediverse', count=99)
        env.community.topic_id = old.id
        db.session.commit()

        assert _edit(env, topic=-1).status_code == 302

        assert env.community.topic_id is None
        assert db.session.get(Topic, old.id).num_communities == 0

    def test_a_save_that_does_not_move_the_community_leaves_the_counts_alone(
            self, env):
        """The count is seeded to a value that a recount cannot give."""
        topic = self._topic('fediverse', count=99)
        env.community.topic_id = topic.id
        db.session.commit()

        assert _edit(env, topic=topic.id).status_code == 302

        assert db.session.get(Topic, topic.id).num_communities == 99

    def test_the_missing_old_topic_guard_cannot_fire(self, env):
        """The route's `if topic:` cannot be false: a foreign key refuses an id with no Topic row, and deleting a topic
        deletes its communities."""
        topic = self._topic('fediverse')
        env.community.topic_id = topic.id
        db.session.commit()
        community_id = env.community.id

        with pytest.raises(Exception) as dangling:
            db.session.execute(
                text('UPDATE community SET topic_id = :topic_id WHERE id = :id'),
                {'topic_id': 999999, 'id': community_id})
            db.session.commit()
        assert 'ForeignKeyViolation' in str(type(dangling.value)) or \
            'is not present in table' in str(dangling.value)
        db.session.rollback()

        db.session.delete(db.session.get(Topic, topic.id))
        db.session.commit()
        assert db.session.get(Community, community_id) is None


def test_the_page_needs_the_permission(app, api_baseline):
    from tests.factories import make_user
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('probeland')
    ordinary = make_user(api_baseline.instance_local, 'ordinary', local=True)
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(ordinary.id)
        session['_fresh'] = True

    response = client.get(f'/admin/community/{community.id}/edit')

    assert response.status_code in (302, 401, 403)
    assert db.session.get(Community, community.id).title == 'probeland'



@pytest.mark.parametrize('ticked', [False, True])
def test_while_a_deletion_waits_the_banned_box_is_what_a_restore_puts_back(env, ticked):
    """The community stays hidden whatever the box says, because only Restore unhides it. The box is filled in from, and
    saved to, the waiting deletion."""
    from app.admin.community_deletion import schedule_deletion
    from app.models import CommunityDeletion
    schedule_deletion(env.community, env.baseline.user1, 'closing it')
    assert _captured_form(env).banned.data is False   # what it was before, not the hiding
    response = _edit(env, banned='y' if ticked else None)
    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(Community, env.community.id).banned is True
    assert db.session.get(CommunityDeletion, env.community.id).was_banned is ticked


def test_a_posting_warning_override_is_stored_sanitised(env):
    """The post page renders it with `|safe`, as it does the warning it replaces."""
    response = _edit(env, posting_warning_override='<strong>Be nice</strong><img src=x onerror=alert(1)>')

    assert response.status_code == 302
    db.session.refresh(env.community)
    assert '<strong>Be nice</strong>' in env.community.posting_warning_override
    assert 'onerror' not in env.community.posting_warning_override
