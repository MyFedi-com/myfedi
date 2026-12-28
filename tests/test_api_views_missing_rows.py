"""What the helpers in app/api/alpha/views.py do with an id nobody holds. Many take a model or an id. For a missing row
they must raise NoResultFound, which `shared_error_handler` answers with a 400; reading an attribute of None would be
a 500.
"""
import pytest
from flask import g
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.api.alpha import views
from app.models import Site
from app.storefront import domain_for_host

MISSING = 999999


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    db.session.commit()
    return api_baseline


class TestAnIdNobodyHolds:
    """The helpers called one by one. TestThePropertyForTheWholeFile covers any others."""

    @pytest.mark.parametrize('call', [
        pytest.param(lambda: views.post_view(MISSING, 1), id='post_view'),
        pytest.param(lambda: views.user_view(MISSING, 1), id='user_view'),
        pytest.param(lambda: views.community_view(MISSING, 1), id='community_view'),
        pytest.param(lambda: views.flair_view(MISSING), id='flair_view'),
        pytest.param(lambda: views.reply_view(MISSING, 1), id='reply_view'),
        pytest.param(lambda: views.instance_view(MISSING, 1), id='instance_view'),
        pytest.param(lambda: views.conversation_information_view(MISSING),
                     id='conversation_information_view'),
        pytest.param(lambda: views.conversation_report_view(MISSING),
                     id='conversation_report_view'),
    ])
    def test_it_raises_no_result_found(self, env, call):
        with pytest.raises(NoResultFound):
            call()

    def test_feed_view(self, env):
        """The other arguments are all None: they are read only after the id is resolved."""
        import inspect

        parameters = list(inspect.signature(views.feed_view).parameters)
        arguments = {name: None for name in parameters[2:]}

        with pytest.raises(NoResultFound):
            views.feed_view(MISSING, 1, **arguments)

    def test_topic_view(self, env):
        import inspect

        parameters = list(inspect.signature(views.topic_view).parameters)
        arguments = {name: None for name in parameters[2:]}

        with pytest.raises(NoResultFound):
            views.topic_view(MISSING, 1, **arguments)


class TestAnAccountHiddenHere:
    """An account of a domain that does not federate answers as a missing one off that domain, and there too to a
    reader who is not signed in."""

    @pytest.mark.parametrize('here, signed_in, shown', [
        ('test.piefed.local', False, False), ('test.piefed.local', True, False),
        ('abc.onion', False, False), ('abc.onion', True, True)])
    def test_its_profile_is_no_result_found(self, app, local_only_invisible_world, here, signed_in, shown):
        world = local_only_invisible_world
        g.admin_ids = []
        reader = world.bob.id if signed_in else None

        with app.test_request_context('/'):
            g.storefront = domain_for_host(here)
            assert views.user_view(world.alice, variant=3, user_id=reader)['person_view']['person']['id'] == world.alice.id
            if shown:
                view = views.user_view(world.onionite, variant=3, user_id=reader)
                assert view['person_view']['person']['id'] == world.onionite.id
            else:
                with pytest.raises(NoResultFound):
                    views.user_view(world.onionite, variant=3, user_id=reader)


class TestTheErrorThatReachesTheClient:
    """Why NoResultFound and no other exception."""

    def test_the_handler_maps_it_to_a_400(self, app):
        from app.api.alpha import shared_error_handler

        with app.test_request_context():
            response, status = shared_error_handler(NoResultFound())

        assert status == 400
        assert response.get_json()['status'] == 'Not found'

    def test_an_attribute_error_is_not_mapped(self, app):
        """The handler does not take an AttributeError for a missing row: it is a 500."""
        from app.api.alpha import shared_error_handler

        with app.test_request_context():
            _response, status = shared_error_handler(
                AttributeError("'NoneType' object has no attribute '__table__'"))

        assert status == 500


class TestAModelStillWorks:
    """The guard is on the id path only."""

    def test_post_view(self, env):
        from app.models import Post

        post = db.session.get(Post, env.post1.id)

        assert views.post_view(post, 1)['id'] == post.id

    def test_user_view(self, env):
        assert views.user_view(env.user1, 1)['id'] == env.user1.id

    def test_reply_view(self, env):
        from app.models import PostReply

        reply = db.session.get(PostReply, env.reply1.id)

        assert views.reply_view(reply, 1)['id'] == reply.id

    def test_an_id_that_does_exist(self, env):
        """The same path with a row to find."""
        assert views.user_view(env.user1.id, 1)['id'] == env.user1.id
        assert views.post_view(env.post1.id, 1)['id'] == env.post1.id
        assert views.reply_view(env.reply1.id, 1)['id'] == env.reply1.id


class TestThePropertyForTheWholeFile:
    """Reads the source, to catch a new helper that resolves an id without the guard."""

    def test_every_get_on_a_resolved_id_is_followed_by_a_none_check(self):
        import ast
        from pathlib import Path

        source = Path('app/api/alpha/views.py').read_text(encoding='utf8')
        tree = ast.parse(source)

        offenders = []
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            arguments = node.args.args
            if not arguments or not arguments[0].annotation:
                continue
            if 'int' not in ast.unparse(arguments[0].annotation):
                continue
            body = ast.unparse(node)
            if 'db.session.get' not in body:
                continue  # `.one()` raises NoResultFound by itself
            after = body.split('db.session.get', 1)[1][:400]
            if 'is None' not in after or 'NoResultFound' not in after:
                offenders.append(f'{node.name} (line {node.lineno})')

        assert offenders == [], (
            'these resolve an id with db.session.get and do not raise NoResultFound '
            'for a missing row: ' + ', '.join(offenders))
