"""`name@server` handles in the alpha API: `normalise_actor_string` turns one into a pair, and the post listings, user
lookup, resolve_object and view helpers go through it. A string that is not a handle gives ('', ''), which they refuse
with an error of the API's own instead of a Python error."""
import pytest
from flask import current_app, g

from app import db
from app.activitypub.objects import normalise_actor_string
from app.models import Language, Site
from tests.factories import a_keypair, make_community, make_community_member

NOT_HANDLES = ['a@b@c', 'onlyname@', '@onlydomain', '@', 'a@b@', '',
               '   ', '@@', 'nomarker']


def auth(user):
    return {'Authorization': f'Bearer {user.encode_jwt_token()}'}


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
    for code, name in [('en', 'English'), ('und', 'Undetermined')]:
        db.session.add(Language(code=code, name=name))
    db.session.commit()
    db.session.get(Site, 1).language_id = Language.query.filter_by(
        code='en').one().id
    community = make_community('probeland')
    reader = api_baseline.user2
    reader.private_key, reader.public_key = a_keypair()
    db.session.commit()
    make_community_member(reader, community)
    return SimpleNamespace(client=app.test_client(), community=community,
                           reader=reader, baseline=api_baseline)


class TestTheHelperItself:
    """`normalise_actor_string` itself."""

    @pytest.mark.parametrize('handle,expected', [
        ('someone@remote.test', ('someone', 'remote.test')),
        ('@someone@remote.test', ('someone', 'remote.test')),
        ('!aplace@remote.test', ('aplace', 'remote.test')),
        ('~afeed@remote.test', ('afeed', 'remote.test')),
        ('  someone@remote.test  ', ('someone', 'remote.test')),
        ('SomeOne@Remote.Test', ('someone', 'remote.test')),
    ])
    def test_a_handle_is_split_and_lowercased(self, handle, expected):
        assert normalise_actor_string(handle) == expected

    @pytest.mark.parametrize('handle', NOT_HANDLES)
    def test_anything_else_is_a_pair_of_nothing(self, handle):
        assert normalise_actor_string(handle) == ('', '')

    def test_an_empty_string(self):
        """There is no first character to look at for a marker."""
        assert normalise_actor_string('') == ('', '')

    def test_none(self):
        assert normalise_actor_string(None) == ('', '')

    def test_a_marker_and_nothing_else(self):
        assert normalise_actor_string('@') == ('', '')

    def test_a_marker_followed_by_nothing_but_a_domain(self):
        """The marker is stripped first, so this is the one shape that reaches the check of an empty name."""
        assert normalise_actor_string('!@remote.test') == ('', '')

    def test_a_third_part_is_not_quietly_dropped(self):
        """Dropping it would look a handle naming one server up against another."""
        assert normalise_actor_string(
            'evil@attacker.test@victim.test') == ('', '')

    def test_a_handle_whose_domain_holds_a_port(self):
        assert normalise_actor_string('someone@remote.test:8080') == \
            ('someone', 'remote.test:8080')


class TestTheCommunityNameOnAPostListing:
    """`?community_name=` on post/list, and on post/list2, which has its own copy of the check."""

    @pytest.mark.parametrize('handle', ['a@b@c', 'onlyname@', '@onlydomain',
                                        '@', 'a@b@'])
    def test_a_name_that_is_not_one_is_refused(self, env, handle):
        response = env.client.get(
            f'/api/alpha/post/list?community_name={handle}')
        assert response.status_code == 400
        assert response.json['message'] == 'invalid_request'

    @pytest.mark.parametrize('handle', ['a@b@c', '@', 'a@b@'])
    def test_the_same_when_signed_in(self, env, handle):
        response = env.client.get(
            f'/api/alpha/post/list?community_name={handle}',
            headers=auth(env.reader))
        assert response.status_code == 400
        assert response.json['message'] == 'invalid_request'

    @pytest.mark.parametrize('handle', ['a@b@c', 'onlyname@', '@onlydomain',
                                        '@', 'a@b@'])
    def test_the_second_listing_refuses_them_too(self, env, handle):
        response = env.client.get(
            f'/api/alpha/post/list2?community_name={handle}')
        assert response.status_code == 400
        assert response.json['message'] == 'invalid_request'

    def test_no_python_internals_reach_the_caller(self, env):
        """The API answers an exception with its message, so an unhandled one would show."""
        response = env.client.get('/api/alpha/post/list?community_name=a@b@c')
        assert 'unpack' not in response.json['message']

    def test_a_bare_name_still_means_a_local_community(self, env):
        response = env.client.get(
            '/api/alpha/post/list?community_name=probeland')
        assert response.status_code == 200

    def test_a_full_handle_still_works(self, env):
        server = current_app.config['SERVER_NAME']
        response = env.client.get(
            f'/api/alpha/post/list?community_name=probeland@{server}')
        assert response.status_code == 200

    def test_a_community_nobody_hosts_is_not_an_invalid_request(self, env):
        """It is well formed, so its answer differs from that of a string that is no handle."""
        response = env.client.get(
            '/api/alpha/post/list?community_name=nosuch@nowhere.test')
        assert response.json.get('message') != 'invalid_request'


class TestTheUsernameOnAUserLookup:
    @pytest.mark.parametrize('handle', ['a@b@c', 'onlyname@', '@onlydomain',
                                        '@', 'a@b@'])
    def test_a_username_that_is_not_one_is_refused(self, env, handle):
        response = env.client.get(f'/api/alpha/user?username={handle}')
        assert response.status_code == 400
        assert response.json['message'] == 'invalid_request'

    def test_a_bare_name_still_means_a_local_account(self, env):
        response = env.client.get(
            f'/api/alpha/user?username={env.reader.user_name}')
        assert response.status_code == 200

    def test_a_local_account_by_its_full_handle(self, env):
        server = current_app.config['SERVER_NAME']
        response = env.client.get(
            f'/api/alpha/user?username={env.reader.user_name}@{server}')
        assert response.status_code == 200

    def test_the_handle_is_matched_without_regard_to_case(self, env):
        server = current_app.config['SERVER_NAME']
        response = env.client.get(
            f'/api/alpha/user?username={env.reader.user_name.upper()}@{server.upper()}')
        assert response.status_code == 200


class TestResolvingAnObjectByHandle:
    @pytest.mark.parametrize('query', ['!a@b@c', '@a@b@c', '~a@b@c',
                                       '!a@b@', '@@', '~'])
    def test_a_handle_that_is_not_one_finds_nothing(self, env, query):
        response = env.client.get(f'/api/alpha/resolve_object?q={query}',
                                  headers=auth(env.reader))
        assert response.status_code == 400
        assert response.json['message'] == 'No object found.'
        assert 'unpack' not in response.json['message']


class TestTheViewHelpersTakenDirectly:
    """`community_view` and `get_comm_flair_list`, which take a handle as a string."""

    @pytest.mark.parametrize('handle', ['a@b@c', 'onlyname@', '@onlydomain',
                                        '@', 'a@b@'])
    def test_community_view_refuses_a_handle_that_is_not_one(self, env,
                                                             handle):
        from app.api.alpha.views import community_view
        with pytest.raises(Exception, match='invalid_request'):
            community_view(handle, variant=1)

    @pytest.mark.parametrize('handle', ['a@b@c', '@', 'a@b@'])
    def test_the_flair_list_refuses_them_too(self, env, handle):
        from app.shared.community_flair import get_comm_flair_list
        with pytest.raises(Exception, match='invalid_request'):
            get_comm_flair_list(handle)

    def test_a_well_formed_handle_nobody_hosts_is_a_different_answer(self,
                                                                     env):
        from app.api.alpha.views import community_view
        with pytest.raises(Exception) as caught:
            community_view('nosuch@nowhere.test', variant=1)
        assert 'invalid_request' not in str(caught.value)

    def test_a_community_that_is_here_is_found_by_its_handle(self, env):
        from app.api.alpha.views import community_view
        server = current_app.config['SERVER_NAME']
        view = community_view(f'probeland@{server}', variant=1)
        assert view['name'] == 'probeland'

    def test_the_flair_list_of_a_community_that_is_here(self, env):
        from app.shared.community_flair import get_comm_flair_list
        server = current_app.config['SERVER_NAME']
        assert get_comm_flair_list(f'probeland@{server}') == []


class TestASearchForAKindOfThingThatIsNotOne:
    """`get_search` with a type it does not know, or none."""

    def test_a_type_nobody_offers_finds_nothing(self, env):
        from app.api.alpha.utils.misc import get_search
        result = get_search(None, {'q': 'anything', 'type_': 'Sandwiches'})
        assert result['communities'] == []
        assert result['posts'] == []
        assert result['users'] == []
        assert result['comments'] == []

    def test_a_search_with_no_type_is_refused(self, env):
        from app.api.alpha.utils.misc import get_search
        with pytest.raises(Exception, match='missing parameters for search'):
            get_search(None, {'q': 'anything'})
