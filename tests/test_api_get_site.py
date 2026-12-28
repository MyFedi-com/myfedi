"""get_site (app/api/alpha/utils/site.py), signed out and signed in: only the second answer has `my_user`."""
from flask import g
from app import db


def test_api_get_site(app, api_baseline):
    from app.api.alpha.utils.site import get_site
    g.site = api_baseline.site

    anon_response = get_site(None)
    assert anon_response is not None and 'version' in anon_response
    assert 'my_user' not in anon_response

    for hide_read_posts in (True, False):
        api_baseline.user1.hide_read_posts = hide_read_posts
        db.session.commit()
        logged_in_response = get_site(f'Bearer {api_baseline.user1.encode_jwt_token()}')
        assert logged_in_response is not None and 'version' in logged_in_response
        assert logged_in_response['my_user']['local_user_view']['local_user']['show_read_posts'] is not hide_read_posts
