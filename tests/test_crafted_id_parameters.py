"""Query-string ids that are not ids: `topic_id` and `feed_id` on a tag's posts, `topic_id` on the new feed page, and
`communities` on the modlog.

An unparsed string would reach the database, and the driver's error becomes a 500. `type=int` turns it into the default,
as if the parameter were absent. A topic or feed id that names no row is a 404 instead, however large it is.
"""
import pytest

from app import db
from app.models import Site, Tag, Topic
from tests.factories import (make_community, make_instance, make_local_feed,
                             make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'

# What a stale link or a crafted request can hold that is not an id. A `<select>` with nothing chosen sends the empty
# string.
NOT_IDS = ['abc', '1.5', 'null', 'None', '-', '0x1', '1e3', '',
           ' 1 ', '1;drop', '%00']

# A number, so `type=int` accepts it. It names no row, so it gets a 404 where NOT_IDS get the default.
TOO_LARGE_FOR_THE_COLUMN = '999999999999999999999999'


@pytest.fixture
def env(app, db_session):
    """A topic, a feed and a tag, each with a post, so a real id has something to find."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    instance = make_instance(HOST, software='piefed')
    make_user(instance, 'founder', local=True)
    alice = make_user(instance, 'alice', local=True)
    alice.verified = True
    alice.private_key = 'a-key'
    topic = Topic(name='Fediverse', machine_name='fediverse', num_communities=1,
                  show_posts_in_children=False)
    db.session.add(topic)
    tag = Tag(name='solarstorm', display_as='solarstorm', banned=False,
              post_count=0)
    db.session.add(tag)
    db.session.commit()
    community = make_community('general')
    community.topic_id = topic.id
    feed = make_local_feed('newsfeed', public=True)
    db.session.commit()
    from app.models import FeedItem, post_tag
    db.session.add(FeedItem(feed_id=feed.id, community_id=community.id))
    post = make_post(community, alice, f'https://{HOST}/p/1', title='TAGGEDPOST')
    db.session.execute(post_tag.insert().values(post_id=post.id, tag_id=tag.id))
    db.session.commit()
    from types import SimpleNamespace
    return SimpleNamespace(alice=alice, topic=topic, tag=tag, feed=feed,
                           community=community)


def _logged_in(app, user):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


class TestTheTagPostList:
    """`/tags/posts/<id>`."""

    @pytest.mark.parametrize('value', NOT_IDS)
    def test_a_topic_id_that_is_not_one_is_not_a_500(self, app, env, value):
        from unittest.mock import patch
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(
                f'/tags/posts/{env.tag.id}?topic_id={value}')
        assert response.status_code == 200

    @pytest.mark.parametrize('value', NOT_IDS)
    def test_a_feed_id_that_is_not_one_is_not_a_500(self, app, env, value):
        from unittest.mock import patch
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(
                f'/tags/posts/{env.tag.id}?feed_id={value}')
        assert response.status_code == 200

    @pytest.mark.parametrize('parameter', ['topic_id', 'feed_id'])
    def test_an_unparsable_id_filters_nothing_rather_than_everything(
            self, app, env, parameter):
        """An unreadable id counts as absent, so the list is unfiltered. An empty filter would also avoid the 500, but
        answer "no posts" to a stale link.
        """
        from unittest.mock import patch
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            app.test_client().get(f'/tags/posts/{env.tag.id}?{parameter}=abc')
        titles = [post.title
                  for post in fl.render_template.call_args.kwargs['posts']]
        assert titles == ['TAGGEDPOST']

    @pytest.mark.parametrize('parameter,attribute', [('topic_id', 'topic'),
                                                     ('feed_id', 'feed')])
    def test_an_id_that_is_one_still_filters(self, app, env, parameter,
                                             attribute):
        """The control: a fix that dropped the filters would pass every test above."""
        from unittest.mock import patch
        target = getattr(env, attribute)
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(
                f'/tags/posts/{env.tag.id}?{parameter}={target.id}')
        assert response.status_code == 200
        titles = [post.title
                  for post in fl.render_template.call_args.kwargs['posts']]
        assert titles == ['TAGGEDPOST']

    @pytest.mark.parametrize('parameter', ['topic_id', 'feed_id'])
    @pytest.mark.parametrize('value', ['999999', TOO_LARGE_FOR_THE_COLUMN])
    def test_an_id_naming_nothing_is_still_a_404(self, app, env, parameter,
                                                value):
        """A well-formed id for a row nobody holds is a 404, not an unfiltered page."""
        from unittest.mock import patch
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(
                f'/tags/posts/{env.tag.id}?{parameter}={value}')
        assert response.status_code == 404

    @pytest.mark.parametrize('parameter', ['topic_id', 'feed_id'])
    def test_zero_is_treated_as_absent(self, app, env, parameter):
        """0 is falsy after conversion, as for `community_id` on the same route."""
        from unittest.mock import patch
        with patch('app.tag.routes.flask') as fl:
            fl.render_template.return_value = 'rendered'
            response = app.test_client().get(
                f'/tags/posts/{env.tag.id}?{parameter}=0')
        assert response.status_code == 200


class TestCreatingAFeedFromATopic:
    """`/feed/new?topic_id=`, which fills the form from a topic."""

    @pytest.mark.parametrize('value', NOT_IDS)
    def test_a_topic_id_that_is_not_one_is_not_a_500(self, app, env, value):
        from unittest.mock import patch
        client = _logged_in(app, env.alice)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get(f'/feed/new?topic_id={value}')
        assert response.status_code == 200

    def test_a_topic_that_exists_still_prefills_the_form(self, app, env):
        """The control: the page exists to turn a topic into a feed, so its title, url and communities must fill the
        form.
        """
        from unittest.mock import patch
        client = _logged_in(app, env.alice)
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.feed.routes.render_template', side_effect=fake_render):
            response = client.get(f'/feed/new?topic_id={env.topic.id}')

        assert response.status_code == 200
        form = captured['form']
        assert form.title.data == 'Fediverse'
        assert form.url.data == 'fediverse'
        assert 'general' in form.communities.data

    @pytest.mark.parametrize('value', ['999999', TOO_LARGE_FOR_THE_COLUMN])
    def test_a_topic_id_naming_nothing_is_a_404(self, app, env, value):
        from unittest.mock import patch
        client = _logged_in(app, env.alice)
        with patch('app.feed.routes.render_template', return_value='rendered'):
            response = client.get(f'/feed/new?topic_id={value}')
        assert response.status_code == 404

    def test_the_parameter_is_read_once(self, app, env):
        """With two reads, a guard and the value it guards can come to disagree."""
        import ast
        import inspect
        from app.feed.routes import feed_new
        tree = ast.parse(inspect.getsource(feed_new).lstrip())
        reads = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)
                 and node.func.attr == 'get'
                 and any(isinstance(a, ast.Constant) and a.value == 'topic_id'
                         for a in node.args)]
        assert len(reads) == 1


class TestTheModlogCommunityFilter:
    """`/modlog?communities=`."""

    @pytest.mark.parametrize('value', NOT_IDS + [TOO_LARGE_FOR_THE_COLUMN])
    def test_a_community_id_that_is_not_one_is_not_a_500(self, app, env, value):
        """The modlog needs no login."""
        response = app.test_client().get(f'/modlog?communities={value}')
        assert response.status_code == 200

    def test_a_community_that_exists_still_filters(self, app, env):
        """The control. The id is passed to the template as well as to the query."""
        from unittest.mock import patch
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.main.routes.render_template', side_effect=fake_render):
            response = app.test_client().get(
                f'/modlog?communities={env.community.id}')

        assert response.status_code == 200
        assert captured['community_id'] == env.community.id

    def test_the_empty_string_still_means_no_filter(self, app, env):
        """`type=int` answers its default for it."""
        from unittest.mock import patch
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.main.routes.render_template', side_effect=fake_render):
            app.test_client().get('/modlog?communities=')

        assert captured['community_id'] == 0

    def test_an_unparsable_id_means_no_filter_rather_than_no_entries(
            self, app, env):
        from unittest.mock import patch
        captured = {}

        def fake_render(template, **kwargs):
            captured.update(kwargs)
            return 'rendered'

        with patch('app.main.routes.render_template', side_effect=fake_render):
            app.test_client().get('/modlog?communities=abc')

        assert captured['community_id'] == 0


def test_the_feed_branchs_own_404_can_no_longer_be_observed(app, env):
    """`tag_posts` aborts for a missing feed, and the visibility check on the next line would refuse it as well. So no
    request can show that the first check works.
    """
    from app.utils import feed_readable_by
    assert feed_readable_by(None, env.alice.id) is False


def test_an_id_too_large_for_the_column_matches_no_row(app, env):
    """`type=int` is enough without an upper bound: SQLAlchemy binds the number as a parameter, and Postgres compares it
    without forcing it into the column's type.
    """
    assert db.session.get(Topic, 10 ** 24) is None
    assert app.test_client().get(f'/post/{10 ** 24}').status_code == 404
