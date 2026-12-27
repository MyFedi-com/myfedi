"""`/share`, the public page that a browser's share sheet or a bookmarklet opens. It preselects the community the user
last cross-posted to, from the `cross_post_community_id` cookie, and lists the communities that already have the link.
No account is needed. A bad cookie must not cause an error, and a missing url is a 400.
"""
import itertools

import pytest
from flask import g

from app import db
from app.models import Community, Language, Site
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_user)

pytestmark = pytest.mark.usefixtures('site')
HOST = 'test.piefed.local'
URL = 'https://example.com/an-article'


@pytest.fixture
def env(app, db_session):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance(HOST)
    make_user(local, 'founder', local=True)
    alice = make_user(local, 'alice', local=True)
    alice.verified = True
    joined = make_community('general')
    elsewhere = make_community('elsewhere')
    db.session.add(Language(code='und', name='Undetermined'))
    db.session.commit()
    make_community_member(alice, joined)
    g.admin_ids = []
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(alice.id)
        sess['_fresh'] = True
    return client, joined, elsewhere, alice


def share(client, cookie=None, **params):
    if cookie is not None:
        client.set_cookie('cross_post_community_id', cookie, domain=HOST)
    params.setdefault('url', URL)
    return client.get('/share', query_string=params)


class TestTheRememberedCommunityCookie:
    """A usable cookie preselects its community, and any other leaves the field empty."""
    @staticmethod
    def _selected(response) -> bytes:
        """The community that is marked `selected`. Its id alone proves nothing, because every community the user can
        choose is in the dropdown.
        """
        import re

        found = re.findall(rb'<option selected value="(\d+)"', response.data)
        return found[0] if found else b''

    def test_a_usable_cookie_preselects_that_community(self, app, env):
        """The other tests here would also pass if the cookie were never read."""
        client, joined, elsewhere, alice = env

        response = share(client, str(elsewhere.id))

        assert response.status_code == 200
        assert self._selected(response) == str(elsewhere.id).encode()

    def test_without_a_cookie_nothing_is_preselected(self, app, env):
        client, joined, elsewhere, alice = env

        assert self._selected(share(client)) == b''

    @pytest.mark.parametrize('cookie', ['abc', 'null', '1.5', '-1', 'NaN',
                                        '0x2', ' ', '2;3'])
    def test_a_cookie_that_is_not_a_number_does_not_raise(self, app, env, cookie):
        client, joined, elsewhere, alice = env

        response = share(client, cookie)

        assert response.status_code == 200
        assert self._selected(response) == b'', 'an unusable cookie selected one'

    @pytest.mark.parametrize('cookie', ['999999', '0'])
    def test_a_cookie_naming_no_community_does_not_raise(self, app, env, cookie):
        client, joined, elsewhere, alice = env

        response = share(client, cookie)

        assert response.status_code == 200
        assert self._selected(response) == b''

    def test_a_deleted_community_is_not_preselected(self, app, env):
        client, joined, elsewhere, alice = env
        gone_id = elsewhere.id
        db.session.delete(elsewhere)
        db.session.commit()

        response = share(client, str(gone_id))

        assert response.status_code == 200
        assert self._selected(response) == b''

    def test_a_padded_cookie_is_honoured(self, app, env):
        client, joined, elsewhere, alice = env

        response = share(client, f'  {elsewhere.id}  ')

        assert response.status_code == 200
        assert self._selected(response) == str(elsewhere.id).encode()


class TestTheUrlParameter:
    """What `url` may be, and how it is changed before the lookup."""
    def test_a_request_with_no_url_is_a_400(self, app, env):
        client, joined, elsewhere, alice = env

        assert client.get('/share').status_code == 400

    def test_an_empty_url_is_a_400(self, app, env):
        client, joined, elsewhere, alice = env

        assert client.get('/share', query_string={'url': ''}).status_code == 400

    def test_a_whitespace_only_url_is_served(self, app, env):
        """Only a missing or empty url is refused, not a blank one."""
        client, joined, elsewhere, alice = env

        assert client.get('/share',
                          query_string={'url': '   '}).status_code == 200

    def test_a_youtu_be_link_is_canonicalised_before_the_lookup(self, app, env):
        """Asserted through the "already shared" lookup, because the page never shows the url."""
        client, joined, elsewhere, alice = env
        # Without `www.`, which is the form remove_tracking_from_link makes. The lookup needs an exact match.
        canonical = 'https://youtube.com/watch?v=dQw4w9WgXcQ'
        a_post_with_url(joined, alice, url=canonical, title='YOUTUBEPOST')

        response = share(client, url='https://youtu.be/dQw4w9WgXcQ?si=trackingid')

        assert response.status_code == 200
        assert PHRASE in response.data

    def test_the_page_renders_its_form(self, app, env):
        """The page does not show the url, so this checks the form."""
        client, joined, elsewhere, alice = env

        response = share(client)

        assert b'which_community' in response.data


PHRASE = b'already been shared'


_post_counter = itertools.count(1)


def a_post_with_url(community, user, url=URL, **columns):
    """A post of `url`, which make_post has no parameter for. The ap_id is counted, because it must be unique and
    several tests make two posts of one url.
    """
    post = make_post(community, user,
                     f'https://test.piefed.local/p/{next(_post_counter)}',
                     **columns)
    post.url = url
    db.session.commit()
    return post


class TestCommunitiesThatAlreadyHaveTheLink:
    """Asserted on the page's own phrase, because share.html shows the community's name and never the post's title."""

    def test_a_community_with_the_same_url_is_listed(self, app, env):
        client, joined, elsewhere, alice = env
        a_post_with_url(joined, alice, title='ALREADYPOSTED')

        response = share(client)

        assert PHRASE in response.data
        assert b'general' in response.data

    def test_a_deleted_post_does_not_count(self, app, env):
        client, joined, elsewhere, alice = env
        a_post_with_url(joined, alice, title='REMOVEDPOST').deleted = True
        db.session.commit()

        assert PHRASE not in share(client).data

    def test_a_bots_post_does_not_count(self, app, env):
        client, joined, elsewhere, alice = env
        a_post_with_url(joined, alice, title='BOTPOST').from_bot = True
        db.session.commit()

        assert PHRASE not in share(client).data

    def test_a_microblog_post_does_not_500_the_page(self, app, env):
        """Untitled Mastodon posts are microblog posts and can be in any community. The page looks up a post for each
        community it lists, so both queries must leave them out.
        """
        client, joined, elsewhere, alice = env
        a_post_with_url(joined, alice, title='MICROBLOGPOST', microblog=True)

        response = share(client)

        assert response.status_code == 200
        assert PHRASE not in response.data

    def test_a_microblog_post_beside_an_ordinary_one_still_lists_it(self, app, env):
        client, joined, elsewhere, alice = env
        a_post_with_url(joined, alice, title='MICROBLOGPOST', microblog=True)
        a_post_with_url(elsewhere, alice, title='ORDINARYPOST')

        response = share(client)

        assert response.status_code == 200
        assert PHRASE in response.data
        assert b'elsewhere' in response.data


class TestWhoMayUseIt:
    """The page works without signing in."""
    def test_an_anonymous_visitor_is_served(self, app, env):
        """A browser's share sheet opens it before the visitor has signed in."""
        response = app.test_client().get('/share', query_string={'url': URL})

        assert response.status_code in (200, 302)

    def test_an_anonymous_visitor_with_a_bad_cookie_is_served(self, app, env):
        client = app.test_client()
        client.set_cookie('cross_post_community_id', 'abc', domain=HOST)

        response = client.get('/share', query_string={'url': URL})

        assert response.status_code in (200, 302)


class TestVisibility:
    """The page must not tell what the viewer may not see."""
    def test_a_followers_only_post_does_not_reveal_that_the_link_was_shared(self, env):
        client, joined, elsewhere, alice = env
        author = make_user(make_instance('m.example'), 'bob')
        post = make_post(elsewhere, author, 'https://m.example/s/1')
        post.url = URL
        post.visibility = 'followers'
        db.session.commit()
        assert b'already been shared' not in share(client).data
        post.visibility = 'public'
        db.session.commit()
        assert b'already been shared' in share(client).data
