"""Blocking an instance through the API hides its posts from the post list, and unblocking brings them back."""
import pytest
from flask import g
from sqlalchemy import desc

from app.models import Community, User
from app import db


def test_api_instance_blocks(app, api_baseline):
    from app.api.alpha.utils.site import post_site_block
    from app.api.alpha.utils.post import get_post_list

    # get_post_list reads g.admin_ids, which a request hook sets in a real request
    g.admin_ids = []

    user_id = api_baseline.user1.id
    user = db.session.get(User, user_id)
    assert user is not None and hasattr(user, 'id')
    jwt = user.encode_jwt_token()
    assert jwt is not None
    auth = f'Bearer {jwt}'

    data = {"instance_id": 1, "block": True}
    with pytest.raises(Exception) as ex:
        post_site_block(auth, data)
    assert str(ex.value) == 'You cannot block the local instance.'

    high_post_community = Community.query.filter(Community.instance_id != 1).order_by(
        desc(Community.post_count)).first()
    assert high_post_community is not None and hasattr(high_post_community, 'id')

    data = {"community_id": high_post_community.id}
    response = get_post_list(auth, data)
    assert 'posts' in response and len(response['posts']) > 0

    data = {"instance_id": high_post_community.instance_id, "block": True}
    response = post_site_block(auth, data)
    assert 'blocked' in response and response['blocked'] == True
    data = {"community_id": high_post_community.id}
    response = get_post_list(auth, data)
    assert 'posts' in response and len(response['posts']) == 0

    data = {"instance_id": high_post_community.instance_id, "block": False}
    response = post_site_block(auth, data)
    assert 'blocked' in response and response['blocked'] == False
    data = {"community_id": high_post_community.id}
    response = get_post_list(auth, data)
    assert 'posts' in response and len(response['posts']) > 0
