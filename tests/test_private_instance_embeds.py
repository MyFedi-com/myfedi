"""A private instance's embeds and calendars are closed to an anonymous reader, like the post's own page.

They use `login_required_if_private_instance`, not the 404 that the RSS routes give: a feed reader can't log in, but a
person who follows an embed link can, and a member may see their own instance's embeds.
"""
import pytest

from app import db
from app.models import Site
from tests.factories import make_community, make_instance, make_post, make_site, make_user

HOST = 'test.piefed.local'
SECRET = 'SECRET TITLE'


@pytest.fixture
def seeded(app, db_session):
    """A local author's post in a public community."""
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    instance = make_instance(HOST, software='piefed')
    author = make_user(instance, 'author', local=True)
    author.ap_profile_id = f'https://{HOST}/u/author'
    author.ap_public_url = f'https://{HOST}/u/author'
    author.ap_domain = HOST
    community = make_community('general')
    community.private = False
    post = make_post(community, author, f'https://{HOST}/p/1', title=SECRET)
    db.session.commit()
    return SimpleNamespace(site=site, community=community, author=author, post=post)


def _urls(seeded):
    """Each embed and calendar route by name, for the seeded post and community."""
    p = seeded.post.id
    return {
        'the embed page': f'/post/{p}/embed',
        'the embed code': f'/post/{p}/embed_code',
        'the oembed document': f'/post/{p}/oembed',
        "a post's calendar": f'/post/{p}/ical',
        "a community's calendar": f'/community/{seeded.community.name}/ical',
    }


class TestAPrivateInstance:
    """An anonymous reader is sent to the login page; a member is not."""
    @pytest.mark.parametrize('name', list(_urls.__wrapped__ if hasattr(_urls, '__wrapped__')
                                          else ['the embed page', 'the embed code',
                                                'the oembed document',
                                                "a post's calendar",
                                                "a community's calendar"]))
    def test_an_anonymous_reader_is_sent_to_the_login_page(self, app, seeded, name):
        seeded.site.private_instance = True
        db.session.commit()

        response = app.test_client().get(_urls(seeded)[name])

        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']
        assert SECRET not in response.get_data(as_text=True)

    def test_that_is_what_the_posts_own_page_already_did(self, app, seeded):
        """The page that the embeds and calendars have to match."""
        seeded.site.private_instance = True
        db.session.commit()

        response = app.test_client().get(f'/post/{seeded.post.id}')

        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']

    def test_a_logged_in_member_still_gets_the_embed(self, app, seeded):
        """A member may read their own instance, which is why these routes don't refuse everyone as the RSS routes do.
        """
        seeded.site.private_instance = True
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(seeded.author.id)
            session['_fresh'] = True

        response = client.get(f'/post/{seeded.post.id}/embed')

        assert response.status_code == 200
        assert SECRET in response.get_data(as_text=True)


class TestAPublicInstance:
    """The controls: refusing everyone would pass every test above."""
    @pytest.mark.parametrize('name', ['the embed page', 'the embed code',
                                      'the oembed document'])
    def test_the_three_that_carried_the_title_still_serve_it(self, app, seeded, name):
        seeded.site.private_instance = False
        db.session.commit()

        response = app.test_client().get(_urls(seeded)[name])

        assert response.status_code == 200
        assert SECRET in response.get_data(as_text=True)

    @pytest.mark.parametrize('name', ["a post's calendar", "a community's calendar"])
    def test_the_two_calendars_are_reached_rather_than_refused(self, app, seeded, name):
        """The seeded post is not an event, so its calendar is a 404 and the community's is empty. What matters is that
        neither is a login redirect.
        """
        seeded.site.private_instance = False
        db.session.commit()

        response = app.test_client().get(_urls(seeded)[name])

        assert response.status_code in (200, 404)
        assert '/auth/login' not in response.headers.get('Location', '')


def test_the_five_routes_carry_the_decorator():
    """Read from the source, so a dropped decorator fails here by name."""
    import ast
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    expected = {('app/post/routes.py', 'post_embed'),
                ('app/post/routes.py', 'post_embed_code'),
                ('app/post/routes.py', 'post_oembed'),
                ('app/post/routes.py', 'show_post_ical'),
                ('app/community/routes.py', 'show_community_ical')}

    for path, name in expected:
        tree = ast.parse((root / path).read_text())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        decorators = {d.id for d in fn.decorator_list if isinstance(d, ast.Name)}

        assert 'login_required_if_private_instance' in decorators, f'{path}:{name}'
