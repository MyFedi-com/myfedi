"""Post and PostReply keep the ids of the Create and Announce that delivered them. PeerTube's announce ids can be longer
than 100 characters, and a narrower column would make every such video fail to insert.
"""
import pytest
import sqlalchemy as sa

from app import db
from app.models import Post, PostReply


@pytest.mark.parametrize('table', ['post', 'post_reply'])
@pytest.mark.parametrize('column', ['ap_create_id', 'ap_announce_id'])
def test_the_activity_id_columns_hold_255_characters(app, db_session, table, column):
    columns = {c['name']: c for c in sa.inspect(db.engine).get_columns(table)}

    assert columns[column]['type'].length == 255


@pytest.mark.parametrize('model', [Post, PostReply])
def test_the_models_agree(model):
    assert model.__table__.c.ap_create_id.type.length == 255
    assert model.__table__.c.ap_announce_id.type.length == 255
