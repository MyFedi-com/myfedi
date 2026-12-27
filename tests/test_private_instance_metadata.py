"""What a private instance tells an anonymous visitor besides its posts: the options menus, which name a post's address
on its home instance, the Mastodon share form, a user's preview card with their bio, and a user's feed list. All of them
are pages a member opens in a browser, so they use `login_required_if_private_instance`.
"""
import pytest

from app import db
from app.models import Site
from tests.factories import make_community, make_instance, make_post, make_site, make_user

HOST = 'test.piefed.local'
SECRET = 'SECRET TITLE'
BIO = 'MY PRIVATE BIO'


@pytest.fixture
def seeded(app, db_session):
    """A local author with a bio, and their post in a public community."""
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    instance = make_instance(HOST, software='piefed')
    author = make_user(instance, 'author', local=True)
    author.ap_profile_id = f'https://{HOST}/u/author'
    author.ap_public_url = f'https://{HOST}/u/author'
    author.ap_domain = HOST
    author.about = BIO
    author.about_html = f'<p>{BIO}</p>'
    community = make_community('general')
    community.private = False
    post = make_post(community, author, f'https://{HOST}/p/1', title=SECRET)
    db.session.commit()
    return SimpleNamespace(site=site, community=community, author=author, post=post)


def _urls(seeded):
    """Each route by name, for the seeded post and author."""
    p, uid = seeded.post.id, seeded.author.id
    return {
        "a post's options menu": f'/post/{p}/options_menu',
        'the same menu with markdown': f'/post/{p}/markdown_source/options_menu',
        'the mastodon share form': f'/post/{p}/share_mastodon',
        "a user's preview card": f'/user/{uid}/preview',
        "a user's feed list": f'/u/{seeded.author.user_name}/feeds',
    }

NAMES = ["a post's options menu", 'the same menu with markdown',
         'the mastodon share form', "a user's preview card", "a user's feed list"]


class TestAPrivateInstance:
    """An anonymous visitor is sent to the login page; a member still gets every page."""
    @pytest.mark.parametrize('name', NAMES)
    def test_an_anonymous_visitor_is_sent_to_the_login_page(self, app, seeded, name):
        seeded.site.private_instance = True
        db.session.commit()

        response = app.test_client().get(_urls(seeded)[name])

        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']

    def test_the_preview_card_no_longer_serves_a_members_bio(self, app, seeded):
        """A bio is written for the instance's members, and user ids are easy to guess."""
        seeded.site.private_instance = True
        db.session.commit()

        body = app.test_client().get(f'/user/{seeded.author.id}/preview').get_data(
            as_text=True)

        assert BIO not in body

    def test_the_options_menu_no_longer_discloses_where_the_post_lives(self, app, seeded):
        """`ap_id` tells a visitor that the post exists here, and where to read it."""
        seeded.site.private_instance = True
        db.session.commit()

        body = app.test_client().get(
            f'/post/{seeded.post.id}/options_menu').get_data(as_text=True)

        assert seeded.post.ap_id not in body

    def test_a_logged_in_member_still_gets_all_five(self, app, seeded):
        seeded.site.private_instance = True
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True

        for name in NAMES:
            assert client.get(_urls(seeded)[name]).status_code == 200, name


class TestAPublicInstance:
    """The controls: refusing everyone would pass every test above."""
    @pytest.mark.parametrize('name', NAMES)
    def test_every_one_of_them_still_answers(self, app, seeded, name):
        seeded.site.private_instance = False
        db.session.commit()

        assert app.test_client().get(_urls(seeded)[name]).status_code == 200

    def test_the_preview_card_still_shows_the_bio(self, app, seeded):
        seeded.site.private_instance = False
        db.session.commit()

        body = app.test_client().get(f'/user/{seeded.author.id}/preview').get_data(
            as_text=True)

        assert BIO in body


def test_the_two_that_needed_nothing_are_stricter_still():
    """A user's own feed list needs a session on a public instance too. Swapping its `@login_required` for the weaker
    decorator would be a loss.
    """
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    for path, name in [('app/user/routes.py', 'user_myfeeds'),
                       ('app/feed/routes.py', 'feeds')]:
        tree = ast.parse((root / path).read_text())
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == name), None)
        if fn is None:
            continue
        decorators = {d.id for d in fn.decorator_list if isinstance(d, ast.Name)}

        assert 'login_required' in decorators, f'{path}:{name}'


def test_the_five_routes_carry_the_decorator():
    """Read from the source, so a dropped decorator fails here by name."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    expected = {('app/post/routes.py', 'post_options'),
                ('app/post/routes.py', 'post_reply_options'),
                ('app/post/routes.py', 'post_share_mastodon'),
                ('app/user/routes.py', 'user_preview'),
                ('app/user/routes.py', 'user_feeds')}

    for path, name in expected:
        tree = ast.parse((root / path).read_text())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        decorators = {d.id for d in fn.decorator_list if isinstance(d, ast.Name)}

        assert 'login_required_if_private_instance' in decorators, f'{path}:{name}'
