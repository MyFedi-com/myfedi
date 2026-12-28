"""Saving and unsaving a post through the API's `put_post_save`, on the api_baseline rows."""
import pytest
from flask import g
from sqlalchemy import text

from app import db
from app.constants import POST_STATUS_REVIEWING
from app.models import Post, PostBookmark, User


def test_api_post_bookmarks(app, api_baseline):
    from app.api.alpha.utils.post import put_post_save

    # A real request gets g.admin_ids from a before_request hook, and post_view reads it. Nobody seeded here needs to
    # be an admin.
    g.admin_ids = []

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    existing_bookmarks = db.session.execute(text('SELECT post_id FROM "post_bookmark" WHERE user_id = :user_id'),
                                            {"user_id": user_id}).scalars()
    post = Post.query.filter(Post.id.not_in(existing_bookmarks), Post.deleted == False,
                             Post.status > POST_STATUS_REVIEWING).first()
    assert post is not None and hasattr(post, 'id')

    data = {"post_id": post.id, "save": True}
    result = put_post_save(auth, data)
    assert result is not None and result['post_view']['saved'] == True
    data = {"post_id": post.id, "save": False}
    result = put_post_save(auth, data)
    assert result is not None and result['post_view']['saved'] == False

    data = {"post_id": post.id, "save": False}
    with pytest.raises(Exception) as ex:
        put_post_save(auth, data)
    assert str(ex.value) == 'This post was not bookmarked.'


def test_saving_a_saved_post_again_is_refused(app, api_baseline):
    from app.api.alpha.utils.post import put_post_save

    g.admin_ids = []
    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    data = {'post_id': api_baseline.post1.id, 'save': True}
    put_post_save(auth, data)

    with pytest.raises(Exception) as ex:
        put_post_save(auth, data)

    assert str(ex.value) == 'This post has already been bookmarked.'
    assert PostBookmark.query.filter_by(post_id=api_baseline.post1.id).count() == 1


def test_a_deleted_post_can_be_saved_and_unsaved(app, api_baseline):
    """Records what happens today: unlike a subscription, a bookmark does not ask whether the post is deleted."""
    from app.api.alpha.utils.post import put_post_save

    g.admin_ids = []
    auth = f'Bearer {api_baseline.user1.encode_jwt_token()}'
    api_baseline.post1.deleted = True
    db.session.commit()

    for save in (True, False):
        result = put_post_save(auth, {'post_id': api_baseline.post1.id, 'save': save})
        assert result['post_view']['saved'] is save
        assert PostBookmark.query.filter_by(post_id=api_baseline.post1.id).count() == int(save)
