"""More of app/main/routes.py: the menus, the share page, the bot challenge, the honeypot, the random-community
links and the content warning.
"""
import pytest
from flask import current_app, g

from app import db
from app.models import Community, Instance, Site
from tests.factories import (make_community, make_community_member,
                             make_instance, make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = [api_baseline.user1.id]
    g.site = db.session.get(Site, 1)
    g.site.private_instance = False
    community = make_community('probeland')
    community.show_all = True
    community.post_count = 1
    author = api_baseline.user2
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/s/1')
    post.url = 'https://example.test/an-article'
    db.session.commit()
    return SimpleNamespace(client=app.test_client(), site=g.site,
                           community=community, author=author, post=post,
                           reader=api_baseline.user3,
                           baseline=api_baseline)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


class TestTheMenus:
    """The menus and directory pages, which name local and remote communities apart only for a reader who turned on
    instance details.
    """
    @pytest.mark.parametrize('path', ['/communities_menu', '/explore_menu',
                                      '/topics_menu', '/feeds_menu'])
    def test_a_menu_without_an_account(self, env, path):
        assert env.client.get(path).status_code == 200

    @pytest.mark.parametrize('path', ['/communities_menu', '/explore_menu',
                                      '/topics_menu', '/feeds_menu'])
    def test_a_menu_with_an_account(self, env, path):
        login(env.client, env.author)
        assert env.client.get(path).status_code == 200

    def test_the_communities_menu_lists_your_favourites(self, env):
        from app.models import CommunityFavorite
        db.session.add(CommunityFavorite(user_id=env.author.id,
                                         community_id=env.community.id))
        db.session.commit()
        login(env.client, env.author)
        response = env.client.get('/communities_menu')
        assert response.status_code == 200
        assert 'probeland' in response.get_data(as_text=True)

    @pytest.mark.parametrize('details', [False, True])
    def test_the_communities_menu_with_and_without_instance_details(self, env, details):
        # With a joined community the full menu renders.
        env.author.show_instance_details = details
        db.session.commit()
        login(env.client, env.author)
        page = env.client.get('/communities_menu').get_data(as_text=True)
        assert ('Local communities' in page) is details
        assert ('Add remote community' in page) is details
        assert ('>Add community<' in page) is not details
        assert '/community/add_remote' in page

    def test_the_short_communities_menu_hides_local_communities_without_instance_details(self, env):
        """Anonymous readers never see instance details."""
        page = env.client.get('/communities_menu').get_data(as_text=True)
        assert 'Local communities' not in page
        assert 'All communities' in page

    @pytest.mark.parametrize('details', [False, True])
    def test_the_communities_page_with_and_without_instance_details(self, env, details):
        env.author.show_instance_details = details
        db.session.commit()
        login(env.client, env.author)
        page = env.client.get('/communities').get_data(as_text=True)
        assert ('id="home_select"' in page) is details
        assert ('Add remote community' in page) is details
        assert ('Add community from another instance' in page) is details
        assert ('aria-label="Add community"' in page) is not details
        assert '/community/add_remote' in page
        assert ('Create local community' in page) is details
        assert ('>Create community<' in page) is not details
        assert '/community/add_local' in page

    @pytest.mark.parametrize('details', [False, True])
    def test_the_search_page_add_button_with_and_without_instance_details(self, env, details):
        env.author.show_instance_details = details
        db.session.commit()
        login(env.client, env.author)
        page = env.client.get('/search').get_data(as_text=True)
        assert ('Add remote community' in page) is details
        assert ('from another instance?' in page) is details
        assert ('your local instance' in page) is details
        assert ('Trying to add a community or post?' in page) is not details
        assert ('add it here' in page) is not details
        assert ('Retrieve remote post' in page) is details
        assert ('>Retrieve post<' in page) is not details
        assert ('>Add community<' in page) is not details
        assert '/community/add_remote' in page

    def test_the_communities_page_signed_out_has_no_location_filter(self, env):
        page = env.client.get('/communities').get_data(as_text=True)
        assert 'id="home_select"' not in page

    @pytest.mark.parametrize('path', ['/topics', '/feeds', '/explore'])
    def test_the_directory_pages(self, env, path):
        assert env.client.get(path).status_code == 200


class TestTheShareSheet:
    """`/share`; tests/test_main_share.py covers it in full."""
    def test_sharing_a_link(self, env):
        response = env.client.get(
            '/share?url=https://example.test/an-article&title=a+title')
        assert response.status_code == 200

    def test_sharing_a_link_that_is_already_posted(self, env):
        response = env.client.get(
            '/share?url=https://example.test/an-article')
        assert response.status_code == 200
        assert 'probeland' in response.get_data(as_text=True)

    def test_naming_no_link_at_all(self, env):
        assert env.client.get('/share').status_code == 400

    def test_naming_an_empty_link(self, env):
        assert env.client.get('/share?url=').status_code == 400

    def test_the_community_last_used_is_remembered(self, env):
        env.client.set_cookie('cross_post_community_id',
                              str(env.community.id))
        response = env.client.get(
            '/share?url=https://example.test/an-article')
        assert response.status_code == 200


class TestTheBotChallenge:
    """`/anoobis`; tests/test_main_anoobis.py covers it in full."""
    def test_it_answers_without_a_next(self, env):
        response = env.client.get('/anoobis')
        assert response.status_code == 200
        assert response.get_data(as_text=True) == ''

    def test_a_next_on_this_instance(self, env):
        response = env.client.get('/anoobis?next=/home')
        assert response.status_code == 200

    def test_a_next_somewhere_else_is_refused(self, env):
        response = env.client.get('/anoobis?next=https://evil.test/x')
        assert response.status_code == 403

    def test_a_next_with_a_scheme_that_is_not_http(self, env):
        """The challenge page puts `next` in `location.href`, where a javascript: address would run."""
        response = env.client.get('/anoobis?next=javascript:alert(1)')
        assert response.status_code == 403

    def test_a_challenge_result_nobody_asked_for(self, env):
        response = env.client.get('/bot_challenge/not-a-real-uuid')
        assert response.status_code in (200, 400, 403, 404)


class TestTheHoneyPot:
    """`/honey`, a hidden link that only a scraper follows."""
    def test_it_answers_something(self, env):
        response = env.client.get('/honey')
        assert response.status_code == 200
        assert len(response.get_data(as_text=True)) > 50

    def test_an_account_gets_nothing(self, env):
        """A signed-in reader who follows the hidden link is not a scraper."""
        login(env.client, env.author)
        response = env.client.get('/honey')
        assert response.get_data(as_text=True) == ''

    @pytest.mark.parametrize('header, value', [
        ('Sec-Fetch-Dest', 'image'),
        ('Sec-Fetch-Dest', 'audio'),
        ('Sec-Fetch-Dest', 'video'),
        ('Accept', 'image/webp,*/*'),
    ])
    def test_a_browser_prefetching_media_is_not_a_scraper(self, env, header,
                                                          value):
        response = env.client.get('/honey', headers={header: value})
        assert response.get_data(as_text=True) == ''

    def test_the_path_takes_anything_after_it(self, env):
        assert env.client.get('/honey/whatever').status_code == 200


class TestRandomCommunities:
    """The links to a random community, which must not land on one the reader blocked."""
    @pytest.mark.parametrize('path', ['/random', '/r/random'])
    def test_a_random_community(self, env, path):
        # api_baseline's communities can be picked too, so only the kind of page is checked.
        response = env.client.get(path)
        assert response.status_code == 302
        assert response.headers['Location'].startswith('/c/')

    @pytest.mark.usefixtures('nsfw_shown')
    @pytest.mark.parametrize('path', ['/randomnsfw', '/r/randnsfw',
                                      '/r/randomnsfw'])
    def test_a_random_nsfw_community_when_there_is_none(self, env, path):
        response = env.client.get(path)
        assert response.status_code == 200
        assert 'No communities found' in response.get_data(as_text=True)

    @pytest.mark.usefixtures('nsfw_shown')
    def test_a_random_nsfw_community(self, env):
        env.community.nsfw = True
        db.session.commit()
        response = env.client.get('/randomnsfw')
        assert response.status_code == 302

    def test_an_instance_you_blocked_is_left_out(self, env):
        from tests.factories import make_instance_block
        env.community.instance_id = env.baseline.instance_remote.id
        db.session.commit()
        make_instance_block(env.author, env.baseline.instance_remote)
        login(env.client, env.author)
        response = env.client.get('/random')
        assert response.status_code == 200
        assert 'No communities found' in response.get_data(as_text=True)


class TestTheContentWarning:
    """The page shown before adult content, which must not be cached for everyone."""
    def test_it_answers(self, env):
        response = env.client.get('/content_warning')
        assert response.status_code == 200
        assert 'Vary' in response.headers
        assert 'private' in response.headers['Cache-Control']
