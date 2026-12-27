"""Topics in the admin (list, add, edit, delete), the topic tree those pages read, and deleting a community with its
grace period.

`Topic.parent_id` is a plain integer column: the schema does not say that it names an existing row, or that following it
ends. Many tests here are about orphans and cycles for that reason."""
from unittest.mock import patch

import pytest
from flask import g

from app import cache, db
from app.models import Community, CommunityMember, Site, Topic, User
from tests.conftest import forget_login
from tests.factories import (COMMUNITY_ADMINISTRATION, grant_permissions, grant_permission, make_community,
                             make_community_member, make_user)


@pytest.fixture
def env(app, api_baseline):
    """The baseline site with a client logged in as an admin who may administer communities and topics."""
    from types import SimpleNamespace

    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    admin = make_user(api_baseline.instance_local, 'topicadmin', local=True)
    admin.verified = True
    admin.private_key = 'x'
    db.session.commit()
    grant_permissions(admin, *COMMUNITY_ADMINISTRATION)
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


def a_topic(name, machine_name, parent_id=None, countries=None):
    topic = Topic(name=name, machine_name=machine_name, num_communities=0,
                  parent_id=parent_id, show_posts_in_children=False,
                  countries=countries if countries is not None else [])
    db.session.add(topic)
    db.session.commit()
    return topic


def machine_names(tree):
    return sorted(node['topic'].machine_name for node in tree)


def somebody_else(env, permission='edit cms pages'):
    """Log the client in as an admin holding a different permission."""
    user = make_user(env.baseline.instance_local, 'otheradmin', local=True)
    user.verified = True
    user.private_key = 'x'
    db.session.commit()
    grant_permission(user, permission)
    with env.client.session_transaction() as session:
        session['_user_id'] = str(user.id)
    return user


class TestTheTopicsScreen:
    """The list of topics."""

    def test_it_lists_them(self, env):
        a_topic('Music', 'music')
        response = env.client.get('/admin/topics')
        assert response.status_code == 200
        assert b'Music' in response.data

    def test_somebody_with_another_permission_may_not_see_it(self, env):
        somebody_else(env)
        response = env.client.get('/admin/topics')
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']


class TestAddingATopic:
    """The add form: slugs, parents and countries."""

    def payload(self, env, **overrides):
        data = {'csrf_token': env.token, 'name': 'Music',
                'machine_name': 'Music Genre', 'parent_id': '-1',
                'show_posts_in_children': '', 'countries': ''}
        data.update(overrides)
        return data

    def test_the_form(self, env):
        assert env.client.get('/admin/topic/add').status_code == 200

    def test_one_at_the_top_level(self, env):
        response = env.client.post('/admin/topic/add', data=self.payload(env))
        assert response.status_code == 302
        topic = Topic.query.filter_by(name='Music').one()
        assert topic.parent_id is None
        assert topic.num_communities == 0

    def test_the_slug_is_slugified(self, env):
        env.client.post('/admin/topic/add', data=self.payload(env))
        assert Topic.query.filter_by(name='Music').one().machine_name == \
            'music-genre'

    def test_one_under_a_parent(self, env):
        parent = a_topic('Parent', 'parent')
        env.client.post('/admin/topic/add',
                        data=self.payload(env, parent_id=str(parent.id)))
        assert Topic.query.filter_by(name='Music').one().parent_id == parent.id

    def test_countries_one_per_line(self, env):
        env.client.post('/admin/topic/add',
                        data=self.payload(env, countries='gb\nie\n'))
        assert Topic.query.filter_by(name='Music').one().countries == ['gb', 'ie']

    def test_blank_lines_and_stray_spaces_are_dropped(self, env):
        env.client.post('/admin/topic/add',
                        data=self.payload(env, countries=' gb \n\n\n de\n'))
        assert Topic.query.filter_by(name='Music').one().countries == ['gb', 'de']

    def test_no_countries_at_all(self, env):
        env.client.post('/admin/topic/add', data=self.payload(env))
        assert Topic.query.filter_by(name='Music').one().countries == []

    def test_a_topic_with_no_name_is_refused(self, env):
        response = env.client.post('/admin/topic/add',
                                   data=self.payload(env, name=''))
        assert response.status_code == 200
        assert Topic.query.filter_by(machine_name='music-genre').count() == 0

    def test_a_topic_with_no_slug_is_refused(self, env):
        response = env.client.post('/admin/topic/add',
                                   data=self.payload(env, machine_name=''))
        assert response.status_code == 200
        assert Topic.query.filter_by(name='Music').count() == 0

    def test_somebody_with_another_permission_may_not(self, env):
        somebody_else(env)
        response = env.client.post('/admin/topic/add', data=self.payload(env))
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']
        assert Topic.query.filter_by(name='Music').count() == 0


class TestEditingATopic:
    """The edit form and what each field saves."""

    def payload(self, env, topic, **overrides):
        data = {'csrf_token': env.token, 'name': topic.name,
                'machine_name': topic.machine_name, 'parent_id': '-1',
                'show_posts_in_children': '', 'countries': ''}
        data.update(overrides)
        return data

    def test_the_form_is_filled_in(self, env):
        topic = a_topic('Music', 'music', countries=['gb', 'ie'])
        response = env.client.get(f'/admin/topic/{topic.id}/edit')
        assert response.status_code == 200
        assert b'music' in response.data
        assert b'gb\nie' in response.data or b'gb\r\nie' in response.data

    def test_a_topic_nobody_has(self, env):
        assert env.client.get('/admin/topic/999999/edit').status_code == 404

    def test_renaming_it(self, env):
        topic = a_topic('Music', 'music')
        response = env.client.post(f'/admin/topic/{topic.id}/edit',
                                   data=self.payload(env, topic, name='Sounds'))
        assert response.status_code == 302
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).name == 'Sounds'

    def test_the_new_slug_is_slugified(self, env):
        topic = a_topic('Music', 'music')
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic, machine_name='Loud Music'))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).machine_name == 'loud-music'

    def test_the_community_count_is_refreshed(self, env):
        topic = a_topic('Music', 'music')
        community = make_community('probeland')
        community.topic_id = topic.id
        db.session.commit()
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).num_communities == 1

    def test_giving_it_a_parent(self, env):
        parent = a_topic('Parent', 'parent')
        topic = a_topic('Music', 'music')
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic, parent_id=str(parent.id)))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).parent_id == parent.id

    def test_taking_the_parent_away_again(self, env):
        parent = a_topic('Parent', 'parent')
        topic = a_topic('Music', 'music', parent_id=parent.id)
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic, parent_id='-1'))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).parent_id is None

    def test_countries_are_rewritten(self, env):
        topic = a_topic('Music', 'music', countries=['gb'])
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic, countries='de\nfr'))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).countries == ['de', 'fr']

    def test_show_posts_in_children_can_be_switched_on(self, env):
        topic = a_topic('Music', 'music')
        env.client.post(f'/admin/topic/{topic.id}/edit',
                        data=self.payload(env, topic, show_posts_in_children='y'))
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).show_posts_in_children is True

    def test_an_edit_with_no_name_is_refused(self, env):
        topic = a_topic('Music', 'music')
        response = env.client.post(f'/admin/topic/{topic.id}/edit',
                                   data=self.payload(env, topic, name=''))
        assert response.status_code == 200
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).name == 'Music'

    def test_somebody_with_another_permission_may_not(self, env):
        topic = a_topic('Music', 'music')
        somebody_else(env)
        response = env.client.post(f'/admin/topic/{topic.id}/edit',
                                   data=self.payload(env, topic, name='Sounds'))
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).name == 'Music'


class TestATopicMayNotBeItsOwnAncestor:
    """The form must not offer a topic its own descendants as a parent: a cycle would hide every topic in it."""

    def test_its_own_child_is_not_offered_as_a_parent(self, env):
        from app.admin.util import topics_for_form
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        offered = [topic_id for topic_id, _label in topics_for_form(parent.id)]
        assert child.id not in offered
        assert parent.id not in offered

    def test_nor_is_a_grandchild(self, env):
        from app.admin.util import topics_for_form
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        grandchild = a_topic('Grandchild', 'grandchild', parent_id=child.id)
        offered = [topic_id for topic_id, _label in topics_for_form(parent.id)]
        assert grandchild.id not in offered

    def test_a_topic_outside_the_subtree_still_is(self, env):
        from app.admin.util import topics_for_form
        parent = a_topic('Parent', 'parent')
        a_topic('Child', 'child', parent_id=parent.id)
        elsewhere = a_topic('Elsewhere', 'elsewhere')
        deeper = a_topic('Deeper', 'deeper', parent_id=elsewhere.id)
        offered = [topic_id for topic_id, _label in topics_for_form(parent.id)]
        assert elsewhere.id in offered
        assert deeper.id in offered

    def test_a_child_of_the_topic_being_edited_deeper_in_the_tree(self, env):
        """Here the walk meets the topic being edited below the top level, which is a separate branch of the code."""
        from app.admin.util import topics_for_form
        grandparent = a_topic('Grandparent', 'grandparent')
        middle = a_topic('Middle', 'middle', parent_id=grandparent.id)
        below = a_topic('Below', 'below', parent_id=middle.id)
        deeper = a_topic('Deeper', 'deeper', parent_id=below.id)
        offered = [topic_id for topic_id, _label in topics_for_form(middle.id)]
        assert below.id not in offered
        assert deeper.id not in offered
        assert grandparent.id in offered

    def test_the_post_is_refused_there_too(self, env):
        grandparent = a_topic('Grandparent', 'grandparent')
        middle = a_topic('Middle', 'middle', parent_id=grandparent.id)
        below = a_topic('Below', 'below', parent_id=middle.id)
        response = env.client.post(
            f'/admin/topic/{middle.id}/edit',
            data={'csrf_token': env.token, 'name': 'Middle',
                  'machine_name': 'middle', 'parent_id': str(below.id),
                  'show_posts_in_children': '', 'countries': ''})
        assert response.status_code == 200
        db.session.expire_all()
        assert db.session.get(Topic, middle.id).parent_id == grandparent.id

    def test_the_form_refuses_the_post_that_would_make_a_cycle(self, env):
        """A select field refuses a value that is not among its choices, so not offering it is the refusal."""
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        response = env.client.post(
            f'/admin/topic/{parent.id}/edit',
            data={'csrf_token': env.token, 'name': 'Parent',
                  'machine_name': 'parent', 'parent_id': str(child.id),
                  'show_posts_in_children': '', 'countries': ''})
        assert response.status_code == 200
        db.session.expire_all()
        assert db.session.get(Topic, parent.id).parent_id is None
        assert db.session.get(Topic, child.id).parent_id == parent.id

    def test_a_topic_may_not_be_made_its_own_parent(self, env):
        topic = a_topic('Music', 'music')
        response = env.client.post(
            f'/admin/topic/{topic.id}/edit',
            data={'csrf_token': env.token, 'name': 'Music',
                  'machine_name': 'music', 'parent_id': str(topic.id),
                  'show_posts_in_children': '', 'countries': ''})
        assert response.status_code == 200
        db.session.expire_all()
        assert db.session.get(Topic, topic.id).parent_id is None


class TestThePathOfATopic:
    """`Topic.path()` walks the parents, and must end whatever the column holds."""

    def test_a_topic_at_the_top(self, env):
        assert a_topic('Music', 'music').path() == 'music'

    def test_a_child(self, env):
        parent = a_topic('Parent', 'parent')
        assert a_topic('Child', 'child', parent_id=parent.id).path() == \
            'parent/child'

    def test_a_grandchild(self, env):
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        assert a_topic('Deep', 'deep', parent_id=child.id).path() == \
            'parent/child/deep'

    def test_a_parent_that_is_gone(self, env):
        topic = a_topic('Music', 'music')
        topic.parent_id = 999999
        db.session.commit()
        assert topic.path() == 'music'

    def test_a_cycle_ends_the_walk(self, env):
        """The form does not allow a cycle, but a database may already hold one, and the walk must not run forever. Each
        ancestor is named once."""
        first = a_topic('First', 'first')
        second = a_topic('Second', 'second', parent_id=first.id)
        first.parent_id = second.id
        db.session.commit()
        assert first.path() == 'second/first'

    def test_a_cycle_of_one(self, env):
        topic = a_topic('Music', 'music')
        topic.parent_id = topic.id
        db.session.commit()
        assert topic.path() == 'music'

    def test_a_longer_cycle(self, env):
        first = a_topic('First', 'first')
        second = a_topic('Second', 'second', parent_id=first.id)
        third = a_topic('Third', 'third', parent_id=second.id)
        first.parent_id = third.id
        db.session.commit()
        assert first.path() == 'second/third/first'

    def test_every_topic_in_a_cycle_gets_an_answer(self, env):
        first = a_topic('First', 'first')
        second = a_topic('Second', 'second', parent_id=first.id)
        first.parent_id = second.id
        db.session.commit()
        assert second.path() == 'first/second'


class TestTheTreeTheScreensRead:
    """`topic_tree` must show every topic, whatever its parent_id names."""

    def test_a_parent_and_its_child(self, env):
        parent = a_topic('Parent', 'parent')
        a_topic('Child', 'child', parent_id=parent.id)
        from app.utils import topic_tree
        tree = topic_tree()
        assert machine_names(tree) == ['parent']
        assert machine_names(tree[0]['children']) == ['child']

    def test_a_topic_whose_parent_is_gone_is_shown_at_the_top(self, env):
        """Nothing in the schema stops parent_id naming a deleted row."""
        a_topic('Orphan', 'orphan', parent_id=999999)
        from app.utils import topic_tree
        assert machine_names(topic_tree()) == ['orphan']

    def test_and_its_own_children_come_with_it(self, env):
        orphan = a_topic('Orphan', 'orphan', parent_id=999999)
        a_topic('Below', 'below', parent_id=orphan.id)
        from app.utils import topic_tree
        tree = topic_tree()
        assert machine_names(tree) == ['orphan']
        assert machine_names(tree[0]['children']) == ['below']


class TestDeletingATopic:
    """Deleting a topic: refused while it holds communities, and its children move up."""

    def test_one_with_nothing_in_it(self, env):
        topic = a_topic('Music', 'music')
        response = env.client.post(f'/admin/topic/{topic.id}/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 302
        assert db.session.get(Topic, topic.id) is None

    def test_one_with_communities_is_refused(self, env):
        """`Topic.communities` cascades deletes, so deleting the topic would delete its communities."""
        topic = a_topic('Music', 'music')
        community = make_community('probeland')
        community.topic_id = topic.id
        db.session.commit()
        response = env.client.post(f'/admin/topic/{topic.id}/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 302
        db.session.expire_all()
        assert db.session.get(Topic, topic.id) is not None
        assert db.session.get(Community, community.id) is not None

    def test_the_refusal_says_so(self, env):
        topic = a_topic('Music', 'music')
        community = make_community('probeland')
        community.topic_id = topic.id
        db.session.commit()
        response = env.client.post(f'/admin/topic/{topic.id}/delete',
                                   data={'csrf_token': env.token},
                                   follow_redirects=True)
        assert b'Cannot delete topic' in response.data

    def test_the_count_it_refuses_on_is_recounted_first(self, env):
        """`num_communities` is a stored count, so a stale zero must not allow the delete."""
        topic = a_topic('Music', 'music')
        community = make_community('probeland')
        community.topic_id = topic.id
        topic.num_communities = 0
        db.session.commit()
        env.client.post(f'/admin/topic/{topic.id}/delete',
                        data={'csrf_token': env.token})
        db.session.expire_all()
        assert db.session.get(Topic, topic.id) is not None
        assert db.session.get(Topic, topic.id).num_communities == 1

    def test_its_children_move_up_to_where_it_was(self, env):
        """Left naming the deleted row, they would drop out of the tree."""
        grandparent = a_topic('Grandparent', 'grandparent')
        parent = a_topic('Parent', 'parent', parent_id=grandparent.id)
        child = a_topic('Child', 'child', parent_id=parent.id)
        env.client.post(f'/admin/topic/{parent.id}/delete',
                        data={'csrf_token': env.token})
        db.session.expire_all()
        assert db.session.get(Topic, child.id).parent_id == grandparent.id

    def test_children_of_a_top_level_topic_become_top_level(self, env):
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        env.client.post(f'/admin/topic/{parent.id}/delete',
                        data={'csrf_token': env.token})
        db.session.expire_all()
        assert db.session.get(Topic, child.id).parent_id is None
        from app.utils import topic_tree
        assert machine_names(topic_tree()) == ['child']

    def test_every_child_moves_not_only_the_first(self, env):
        parent = a_topic('Parent', 'parent')
        first = a_topic('First', 'first', parent_id=parent.id)
        second = a_topic('Second', 'second', parent_id=parent.id)
        env.client.post(f'/admin/topic/{parent.id}/delete',
                        data={'csrf_token': env.token})
        db.session.expire_all()
        assert db.session.get(Topic, first.id).parent_id is None
        assert db.session.get(Topic, second.id).parent_id is None

    def test_a_grandchild_stays_where_it_was(self, env):
        parent = a_topic('Parent', 'parent')
        child = a_topic('Child', 'child', parent_id=parent.id)
        grandchild = a_topic('Deep', 'deep', parent_id=child.id)
        env.client.post(f'/admin/topic/{parent.id}/delete',
                        data={'csrf_token': env.token})
        db.session.expire_all()
        assert db.session.get(Topic, grandchild.id).parent_id == child.id

    def test_a_topic_nobody_has(self, env):
        response = env.client.post('/admin/topic/999999/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 404

    def test_somebody_with_another_permission_may_not(self, env):
        topic = a_topic('Music', 'music')
        somebody_else(env)
        response = env.client.post(f'/admin/topic/{topic.id}/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']
        assert db.session.get(Topic, topic.id) is not None

    def test_the_menu_is_rebuilt(self, env):
        """The menu is memoized."""
        from app.utils import menu_topics
        topic = a_topic('Music', 'music')
        assert 'music' in [t.machine_name for t in menu_topics()]
        env.client.post(f'/admin/topic/{topic.id}/delete',
                        data={'csrf_token': env.token})
        assert 'music' not in [t.machine_name for t in menu_topics()]


def finish_due_deletions():
    """Make every scheduled deletion due and run the daily job that carries them out. Returns how many it deleted."""
    from app.admin.routes import delete_due_communities
    from app.models import CommunityDeletion
    from app.utils import utcnow
    for pending in CommunityDeletion.query.all():
        pending.due_at = utcnow()
    db.session.commit()
    return delete_due_communities()


class TestDeletingACommunity:
    """An admin's deletion hides (bans) the community at once and deletes it after the grace period, unless it is
    restored."""

    def test_it_is_hidden_first_and_gone_after_the_grace_period(self, env):
        from app.models import CommunityDeletion
        community = make_community('probeland')
        db.session.commit()
        community_id = community.id
        response = env.client.post(f'/admin/community/{community_id}/delete',
                                   data={'csrf_token': env.token, 'confirm_name': 'probeland',
                              'reason': 'closing it'})
        assert response.status_code == 302
        db.session.expunge_all()
        assert db.session.get(Community, community_id).banned is True
        assert db.session.get(CommunityDeletion, community_id) is not None
        assert finish_due_deletions() == 1
        db.session.expunge_all()
        assert Community.query.filter_by(id=community_id).count() == 0
        assert CommunityDeletion.query.count() == 0

    def test_a_remote_community_with_members(self, env):
        community = make_community('remoteland')
        community.ap_id = 'remoteland@remote.test'
        community.instance_id = env.baseline.instance_remote.id
        db.session.commit()
        make_community_member(env.baseline.user2, community)
        community_id = community.id
        env.client.post(f'/admin/community/{community_id}/delete',
                        data={'csrf_token': env.token, 'confirm_name': 'remoteland',
                              'reason': 'closing it'})
        finish_due_deletions()
        db.session.expunge_all()
        assert Community.query.filter_by(id=community_id).count() == 0
        assert CommunityMember.query.filter_by(
            community_id=community_id).count() == 0

    def test_its_posts_go_with_it(self, env):
        from app.models import Post
        from tests.factories import make_post
        community = make_community('probeland')
        db.session.commit()
        make_community_member(env.baseline.user2, community)
        post = make_post(community, env.baseline.user2,
                         ap_id='https://test.piefed.local/p/77')
        post_id = post.id
        env.client.post(f'/admin/community/{community.id}/delete',
                        data={'csrf_token': env.token, 'confirm_name': 'probeland',
                              'reason': 'closing it'})
        finish_due_deletions()
        db.session.expunge_all()
        assert Post.query.filter_by(id=post_id).count() == 0

    def test_the_confirm_page_names_the_community_and_what_goes(self, env):
        community = make_community('countland')
        community.post_count, community.post_reply_count, community.subscriptions_count = 12, 345, 6
        db.session.commit()

        body = env.client.get(f'/admin/community/{community.id}/delete').get_data(as_text=True)

        assert 'It is hidden at once, and deleted for good in 7 days.' in body
        assert '12 posts and 345 comments are deleted here.' in body
        assert '6 members here lose it.' in body
        assert '<code>countland</code>' in body
        assert Community.query.filter_by(id=community.id).count() == 1, 'opening the page deletes nothing'

    @pytest.mark.parametrize('typed, reason', [('wrongname', 'closing it'), ('typoland', ''), ('', 'closing it')])
    def test_a_wrong_name_or_no_reason_deletes_nothing(self, env, typed, reason):
        community = make_community('typoland')
        db.session.commit()

        from app.models import CommunityDeletion
        response = env.client.post(f'/admin/community/{community.id}/delete',
                                   data={'csrf_token': env.token, 'confirm_name': typed, 'reason': reason})

        assert response.status_code == 200
        assert CommunityDeletion.query.count() == 0
        db.session.expire_all()
        assert db.session.get(Community, community.id).banned is not True
        if typed == 'wrongname':
            assert 'That is not the name of this community.' in response.get_data(as_text=True)

    def test_the_name_may_be_typed_in_any_case_and_with_spaces(self, env):
        community = make_community('caseland')
        db.session.commit()

        from app.models import CommunityDeletion
        response = env.client.post(f'/admin/community/{community.id}/delete',
                                   data={'csrf_token': env.token, 'confirm_name': '  CaseLand ',
                                         'reason': 'closing it'})

        assert response.status_code == 302
        assert db.session.get(CommunityDeletion, community.id).reason == 'closing it'

    def test_the_deletion_is_logged_with_its_reason(self, env):
        from app.models import ModLog
        community = make_community('logland')
        db.session.commit()

        with patch('app.admin.routes.flash') as flashed:
            env.client.post(f'/admin/community/{community.id}/delete',
                            data={'csrf_token': env.token, 'confirm_name': 'logland', 'reason': 'abandoned spam'})

        entry = ModLog.query.filter_by(action='delete_community').one()
        assert (entry.reason, entry.community_id, entry.link_text) == ('abandoned spam', community.id,
                                                                         community.display_name())
        from app.models import CommunityDeletion
        due = db.session.get(CommunityDeletion, community.id).due_at.strftime('%Y-%m-%d')
        assert flashed.call_args.args[0] == (f'{community.display_name()} is hidden now, and will be deleted on {due}. '
                                             'Until then it can be restored from this list.')

    def test_the_log_entry_outlives_the_community(self, env):
        from app.models import ModLog
        community = make_community('outlived')
        db.session.commit()
        community_id = community.id

        env.client.post(f'/admin/community/{community_id}/delete',
                        data={'csrf_token': env.token, 'confirm_name': 'outlived', 'reason': 'gone'})
        finish_due_deletions()

        db.session.expunge_all()
        assert Community.query.filter_by(id=community_id).count() == 0
        entry = ModLog.query.filter_by(action='delete_community').one()
        assert (entry.community_id, entry.reason) == (None, 'gone')
        assert entry.link_text

    def schedule(self, env, name, banned=False):
        """Make a community and schedule its deletion through the page; returns its id."""
        community = make_community(name)
        community.banned = banned
        db.session.commit()
        env.client.post(f'/admin/community/{community.id}/delete',
                        data={'csrf_token': env.token, 'confirm_name': name, 'reason': 'closing it'})
        return community.id

    def test_it_waits_seven_days(self, env):
        from datetime import timedelta
        from app.models import CommunityDeletion
        from app.utils import utcnow
        before = utcnow()
        community_id = self.schedule(env, 'waitland')
        pending = db.session.get(CommunityDeletion, community_id)
        assert before + timedelta(days=7) <= pending.due_at <= utcnow() + timedelta(days=7)
        assert (pending.requested_by, pending.was_banned) == (env.admin.id, False)
        from app.admin.routes import delete_due_communities
        assert delete_due_communities() == 0, 'nothing is due before the grace period is over'
        assert db.session.get(Community, community_id) is not None

    def test_the_list_says_when_and_offers_restore(self, env):
        community_id = self.schedule(env, 'listland')
        body = env.client.get('/admin/communities').get_data(as_text=True)
        assert 'Deleted on ' in body
        assert f'action="/admin/community/{community_id}/restore"' in body
        assert f'<a href="/admin/community/{community_id}/delete">Delete</a>' not in body

    @pytest.mark.parametrize('banned', [False, True])
    def test_a_restore_puts_it_back_as_it_was_and_is_logged(self, env, banned):
        from app.models import CommunityDeletion, ModLog
        community_id = self.schedule(env, 'backland', banned=banned)
        with patch('app.admin.routes.flash') as flashed:
            response = env.client.post(f'/admin/community/{community_id}/restore', data={'csrf_token': env.token})
        assert response.status_code == 302 and response.headers['Location'].endswith('/admin/communities')
        db.session.expire_all()
        community = db.session.get(Community, community_id)
        assert community.banned is banned
        assert db.session.get(CommunityDeletion, community_id) is None
        assert ModLog.query.filter_by(action='restore_community', community_id=community_id).count() == 1
        assert flashed.call_args.args[0] == f'{community.display_name()} is restored, and will not be deleted.'
        assert finish_due_deletions() == 0
        assert db.session.get(Community, community_id) is not None

    def test_restoring_one_not_waiting(self, env):
        community = make_community('neverland')
        db.session.commit()
        with patch('app.admin.routes.flash') as flashed:
            env.client.post(f'/admin/community/{community.id}/restore', data={'csrf_token': env.token})
        assert flashed.call_args.args == (f'{community.display_name()} was not waiting to be deleted.', 'warning')

    def test_a_restore_needs_the_permission_and_a_token(self, env):
        from app.models import CommunityDeletion
        community_id = self.schedule(env, 'guardland')
        assert env.client.post(f'/admin/community/{community_id}/restore', data={}).status_code == 400
        assert env.client.post('/admin/community/999999/restore', data={'csrf_token': env.token}).status_code == 404
        somebody_else(env)
        forget_login()
        response = env.client.post(f'/admin/community/{community_id}/restore', data={'csrf_token': env.token})
        assert 'permission_denied' in response.headers['Location']
        assert db.session.get(CommunityDeletion, community_id) is not None

    def test_a_holder_elsewhere_may_not_restore_this_one(self, env, monkeypatch):
        """The permission is held, but not on this community's domain."""
        from app.models import CommunityDeletion
        community_id = self.schedule(env, 'elsewhereland')
        monkeypatch.setattr('app.admin.routes.user_access', lambda *args, **kwargs: False)
        response = env.client.post(f'/admin/community/{community_id}/restore', data={'csrf_token': env.token})
        assert 'permission_denied' in response.headers['Location']
        assert db.session.get(CommunityDeletion, community_id) is not None

    def test_asking_twice_keeps_the_first_date_and_one_log_entry(self, env):
        from app.models import CommunityDeletion, ModLog
        from app.admin.community_deletion import schedule_deletion
        community_id = self.schedule(env, 'twiceland')
        first = db.session.get(CommunityDeletion, community_id).due_at
        schedule_deletion(db.session.get(Community, community_id), env.admin, 'again')
        pending = db.session.get(CommunityDeletion, community_id)
        assert (pending.due_at, pending.reason) == (first, 'closing it')
        assert ModLog.query.filter_by(action='delete_community').count() == 1

    def test_a_community_gone_another_way_is_skipped(self, env):
        from app.admin.routes import unsubscribe_everyone_then_delete_task
        before = Community.query.count()
        unsubscribe_everyone_then_delete_task(999999)
        assert Community.query.count() == before

    def test_the_daily_jobs_run_it(self):
        from pathlib import Path
        cli = (Path(__file__).resolve().parent.parent / 'app' / 'cli.py').read_text()
        # daily-maintenance runs it as a step; daily-maintenance-celery calls it in debug and queues it otherwise
        assert cli.count('run(delete_due_communities)') == 1
        assert cli.count('delete_due_communities()') == 1 and cli.count('delete_due_communities_task.delay()') == 1

    def test_the_list_links_to_the_confirm_page(self, env):
        community = make_community('listedland')
        db.session.commit()

        body = env.client.get('/admin/communities').get_data(as_text=True)

        assert f'<a href="/admin/community/{community.id}/delete">Delete</a>' in body

    def test_a_community_nobody_has(self, env):
        response = env.client.post('/admin/community/999999/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 404

    def test_somebody_with_another_permission_may_not(self, env):
        community = make_community('probeland')
        db.session.commit()
        somebody_else(env)
        community_id = community.id
        response = env.client.post(f'/admin/community/{community_id}/delete',
                                   data={'csrf_token': env.token})
        assert response.status_code == 302
        assert 'permission_denied' in response.headers['Location']
        db.session.expunge_all()
        assert Community.query.filter_by(id=community_id).count() == 1



class TestNothingElseUnhidesAWaitingDeletion:
    """While an admin's deletion waits, only the admin's Restore unhides the community, not the owner's own. The edit
    form's half is in test_admin_community_edit.py."""

    def test_the_owners_restore_is_refused(self, env, monkeypatch):
        from app.constants import SRC_WEB
        from app.shared.community import restore_community
        community = db.session.get(Community, TestDeletingACommunity.schedule(TestDeletingACommunity(), env,
                                                                            'ownerland'))
        monkeypatch.setattr('app.shared.community.current_user', env.admin)
        monkeypatch.setattr(Community, 'is_owner', lambda self, user=None: True)
        with pytest.raises(Exception, match='Deleted by an admin'):
            restore_community(community.id, SRC_WEB)
        db.session.expire_all()
        assert db.session.get(Community, community.id).banned is True
