"""Post.new and PostReply.new moved out of app/models.py, with what tied the models to the modules that import them."""
import pytest

from app import celery
from app.models import Post, PostReply
from tests.import_graph import import_graph


@pytest.mark.parametrize('model', [Post, PostReply])
def test_the_models_have_no_new(model):
    """A merge from upstream, which still has them there, can put one back beside app/shared/new_content.py: its changes
    would then be in a method nobody calls. Port them to new_post or new_reply and delete the method."""
    assert not hasattr(model, 'new')


def test_the_models_import_nothing_that_imports_them_but_their_own_helpers():
    """The rest of the app imports the models, so an import of it from there puts most of the app in one cycle again."""
    graph = import_graph()
    above = {module for module in graph['app.models'] if 'app.models' in graph.get(module, ())}
    assert above <= {'app.domain_config', 'app.local_only', 'app.storefront'}


@pytest.mark.parametrize('name', ['app.shared.tasks.maintenance.delete_from_s3', 'app.atproto.actors.backfill_task'])
def test_a_task_that_moved_keeps_the_name_it_is_queued_under(app, name):
    """A task queued before an update runs after it."""
    assert name in celery.tasks
