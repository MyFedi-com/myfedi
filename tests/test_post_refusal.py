"""`post_refusal`, which decides whether a reader may open a post's page. `show_post` and a link to a post both ask it,
so that they agree.
"""
import pytest
from flask import current_app
from flask_login import login_user

from app import db
from app.constants import POST_STATUS_DRAFT, VISIBILITY_FOLLOWERS
from app.post.util import NEEDS_LOGIN, deleted_post_state, post_refusal
from app.utils import set_setting
from tests.factories import make_user
from tests.test_local_only_invisible import _post

pytestmark = pytest.mark.usefixtures('site')


def refusal(app, world, change=None, viewer=True, monkeypatch=None, **config):
    """Make a post, apply `change` to it, and answer `(post_refusal, deleted_post_state)` for a signed-in reader, or an
    anonymous one with `viewer=False`. `config` overrides app settings and needs `monkeypatch`.
    """
    post = _post(app, world.clearnet, world.bob)
    if change:
        change(post)
    db.session.commit()
    who = make_user(None, 'carol', local=True) if viewer else None
    with app.test_request_context():
        for key, value in config.items():
            monkeypatch.setitem(current_app.config, key, value)
        if who is not None:
            login_user(who)
        return post_refusal(post), deleted_post_state(post)


def test_an_ordinary_post_is_not_refused(app, local_only_invisible_world):
    assert refusal(app, local_only_invisible_world) == (None, 'live')


@pytest.mark.parametrize('change', [lambda p: setattr(p, 'visibility', VISIBILITY_FOLLOWERS),
                                    lambda p: setattr(p, 'status', POST_STATUS_DRAFT),
                                    lambda p: setattr(p, 'deleted', True)])
@pytest.mark.parametrize('viewer', [True, False])
def test_what_the_reader_may_not_see_is_404(app, local_only_invisible_world, change, viewer):
    assert refusal(app, local_only_invisible_world, change, viewer)[0] == 404


def test_a_private_community_is_403_to_a_reader_who_is_not_a_member(app, local_only_invisible_world):
    assert refusal(app, local_only_invisible_world, lambda p: setattr(p.community, 'private', True))[0] == 403
    assert refusal(app, local_only_invisible_world, lambda p: setattr(p.community, 'private', True), viewer=False)[0] == 403


@pytest.mark.usefixtures('nsfw_shown')
def test_a_restricted_country_is_403_to_a_reader_in_it(app, local_only_invisible_world):
    set_setting('nsfw_country_restriction', 'XX')
    post = _post(app, local_only_invisible_world.clearnet, local_only_invisible_world.bob)
    post.nsfw = True
    carol = make_user(None, 'carol', local=True)
    carol.ip_address_country = 'XX'
    db.session.commit()
    with app.test_request_context():
        login_user(carol)
        assert post_refusal(post) == 403
        carol.ip_address_country = 'YY'
        assert post_refusal(post) is None


@pytest.mark.usefixtures('nsfw_shown')
@pytest.mark.parametrize('warning, kind, outcome', [(False, 'nsfw', NEEDS_LOGIN), (False, 'nsfl', NEEDS_LOGIN),
                                                    (True, 'nsfw', None), (True, 'nsfl', NEEDS_LOGIN)])
def test_an_anonymous_reader_of_adult_content_is_sent_to_log_in(app, local_only_invisible_world, monkeypatch, warning, kind, outcome):
    result = refusal(app, local_only_invisible_world, lambda p: setattr(p, kind, True), viewer=False, monkeypatch=monkeypatch,
                     CONTENT_WARNING=warning)
    assert result[0] == outcome


@pytest.mark.parametrize('kind', ['nsfw', 'nsfl', 'private'])
@pytest.mark.parametrize('viewer', [True, False])
def test_an_unpublished_post_is_404_before_any_other_refusal(app, local_only_invisible_world, kind, viewer):
    """A login page, or a 403, would confirm that the draft exists."""
    def draft(post):
        post.status = POST_STATUS_DRAFT
        setattr(post.community if kind == 'private' else post, kind, True)
    assert refusal(app, local_only_invisible_world, draft, viewer)[0] == 404
