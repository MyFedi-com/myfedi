"""API routes that the gate sweep (tests/test_api_routes_gate_sweep.py) cannot check, because its minimal JSON payload
fails validation first: the uploads, and two schemas that need one of two fields. Also here: `?debug=`, which makes a
list endpoint check its response against its own schema, and what `resolve_object`, the uploads and `image/delete`
answer when they succeed.
"""
import io
from types import SimpleNamespace

import pytest
from flask import current_app, g

from app import db
from app.models import Site
from tests.factories import make_community, make_community_member, make_post, make_user

GATE = 'alpha api is not enabled'


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(client=app.test_client(), app=app, baseline=api_baseline)


def _png():
    return io.BytesIO(
        b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06'
        b'\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00'
        b'\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')


UPLOAD_PATHS = ['/api/alpha/upload/image', '/api/alpha/upload/community_image',
                '/api/alpha/upload/user_image']


class TestTheUploadRoutesGate:
    """The uploads read `file` from a multipart body. The sweep sends JSON, which fails before the gate is reached."""

    @pytest.mark.parametrize('path', UPLOAD_PATHS)
    def test_an_upload_is_refused_while_the_api_is_off(self, env, path):
        response = env.client.post(
            path, data={'file': (_png(), 'photo.png')},
            content_type='multipart/form-data')

        assert response.status_code == 400
        assert response.get_json()['message'] == GATE

    def test_deleting_an_image_is_refused_too(self, env):
        """The fourth route of the group, which takes JSON."""
        response = env.client.post('/api/alpha/image/delete',
                                   json={'file': 'x.png'})

        assert response.status_code == 400
        assert response.get_json()['message'] == GATE

    @pytest.mark.parametrize('path', UPLOAD_PATHS)
    def test_the_gate_is_what_refuses_and_not_the_parser(self, env, path):
        """A malformed request is refused with 400 too, so only the message tells the gate from the parser."""
        parsed = env.client.post(path, data={'file': (_png(), 'photo.png')},
                                 content_type='multipart/form-data')
        unparsed = env.client.post(path, json={})

        assert parsed.get_json()['message'] == GATE
        assert unparsed.get_json().get('message') != GATE


class TestTheOneOfTwoSchemas:
    """These two schemas have no required field, but a `@validates_schema` that wants one of two. The sweep sends
    required fields only, so its empty request is refused before the gate.
    """

    @pytest.mark.parametrize('path,query', [
        ('/api/alpha/user', {'person_id': 1}),
        ('/api/alpha/private_message/conversation', {'person_id': 1}),
    ])
    def test_a_valid_request_reaches_the_gate(self, env, path, query):
        response = env.client.get(path, query_string=query)

        assert response.status_code == 400
        assert response.get_json()['message'] == GATE

    @pytest.mark.parametrize('path', ['/api/alpha/user',
                                      '/api/alpha/private_message/conversation'])
    def test_an_empty_request_is_refused_by_the_schema_instead(self, env, path):
        response = env.client.get(path)

        assert response.status_code == 400
        assert response.get_json().get('message') != GATE


class TestTheDebugBranch:
    """`/post/list`, `/post/list2` and `/comment/list` load their own response through the schema they publish when
    asked for `debug`. The field is declared a Boolean on the request schemas: undeclared, `?debug=false` would arrive
    as a string, which is true, or be dropped.
    """

    @pytest.fixture
    def seeded(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
        community = make_community('debugland')
        author = make_user(None, 'debugauthor', local=True)
        make_community_member(author, community)
        make_post(community, author, ap_id='https://test.piefed.local/d/1')
        db.session.commit()
        return env

    @pytest.mark.parametrize('path', ['/api/alpha/post/list', '/api/alpha/post/list2',
                                      '/api/alpha/comment/list'])
    def test_the_response_validates_against_its_own_schema(self, seeded, path):
        """`.load()` raises on a response that breaks the schema, so a 200 is the proof."""
        response = seeded.client.get(path, query_string={'debug': 'true'})

        assert response.status_code == 200

    @pytest.mark.parametrize('path', ['/api/alpha/post/list', '/api/alpha/post/list2',
                                      '/api/alpha/comment/list'])
    def test_the_ordinary_request_takes_the_other_arm(self, seeded, path):
        response = seeded.client.get(path)

        assert response.status_code == 200

    # Both arms answer a well-formed response alike, so telling them apart takes one that the schema refuses: the
    # endpoint, the name routes.py gives its list helper, and a payload with a field of the wrong type.
    MALFORMED = [
        ('/api/alpha/post/list', 'get_post_list', {'posts': [], 'next_page': 17}),
        ('/api/alpha/post/list2', 'get_post_list2', {'posts': [], 'next_page': 17}),
        ('/api/alpha/comment/list', 'get_reply_list', {'comments': [], 'next_page': 17}),
    ]

    @pytest.mark.parametrize('path,helper,payload', MALFORMED)
    def test_a_bad_response_is_refused_by_the_debug_branch(self, seeded, monkeypatch,
                                                           path, helper, payload):
        """`next_page` is declared a String. Without this, a check that accepted anything would pass the tests above."""
        monkeypatch.setattr(f'app.api.alpha.routes.{helper}',
                            lambda *args, **kwargs: dict(payload))

        response = seeded.client.get(path, query_string={'debug': 'true'})

        # The ValidationError leaves the view, and the app's handler answers 500, so the malformed body is never sent.
        # The message tells this from any other refusal.
        assert response.status_code == 500
        assert response.get_json()['message'] == 'Response validation failed'
        assert 'next_page' in str(response.get_json())

    @pytest.mark.parametrize('path,helper,payload', MALFORMED)
    def test_the_same_bad_response_is_served_without_debug(self, seeded, monkeypatch,
                                                           path, helper, payload):
        """Without `debug` an endpoint does not check itself."""
        monkeypatch.setattr(f'app.api.alpha.routes.{helper}',
                            lambda *args, **kwargs: dict(payload))

        response = seeded.client.get(path)

        assert response.status_code == 200
        assert response.get_json()['next_page'] == 17

    @pytest.mark.parametrize('path,helper,payload', MALFORMED)
    def test_debug_false_takes_the_ordinary_arm(self, seeded, monkeypatch, path, helper,
                                                payload):
        """The string 'false' must not switch the check on."""
        monkeypatch.setattr(f'app.api.alpha.routes.{helper}',
                            lambda *args, **kwargs: dict(payload))

        response = seeded.client.get(path, query_string={'debug': 'false'})

        assert response.status_code == 200
        assert response.get_json()['next_page'] == 17

    def test_a_non_boolean_debug_is_now_a_validation_error(self, seeded):
        """A value that cannot be read as a boolean is refused, not taken as true."""
        response = seeded.client.get('/api/alpha/post/list',
                                     query_string={'debug': 'perhaps'})

        assert response.status_code == 400
        assert response.get_json()['message'] != GATE


class TestTheSuccessReturns:
    """Each checks the shape of the answer, not only the 200: the response schemas drop unknown keys, so a route that
    returned the wrong dict would still answer 200.
    """

    @pytest.fixture
    def signed_in(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
        user = env.baseline.user1
        env.headers = {'Authorization': f'Bearer {user.encode_jwt_token()}'}
        return env

    def test_resolving_a_local_post_by_its_ap_id_returns_a_post_view(self, signed_in):
        """A post is the second kind of object that `resolve_object` looks for, so this also shows that it goes on past
        the first.
        """
        post = signed_in.baseline.post1

        response = signed_in.client.get('/api/alpha/resolve_object',
                                        query_string={'q': post.ap_id},
                                        headers=signed_in.headers)

        assert response.status_code == 200
        assert response.get_json()['post']['post']['id'] == post.id

    def test_resolving_without_a_token_is_refused_400(self, signed_in):
        response = signed_in.client.get('/api/alpha/resolve_object',
                                        query_string={'q': signed_in.baseline.post1.ap_id})

        assert response.status_code == 400
        assert response.get_json()['message'] == 'incorrect_login'

    @pytest.mark.parametrize('path', UPLOAD_PATHS)
    def test_an_upload_returns_the_url_of_the_stored_file(self, signed_in, monkeypatch,
                                                          path):
        """`process_upload` stores and re-encodes the picture and has tests of its own. It is replaced here; the login,
        the multipart parsing and the response schema are real.
        """
        monkeypatch.setattr('app.api.alpha.utils.upload.process_upload',
                            lambda *args, **kwargs: 'https://test.piefed.local/stored.png')

        response = signed_in.client.post(
            path, data={'file': (_png(), 'photo.png')},
            content_type='multipart/form-data', headers=signed_in.headers)

        assert response.status_code == 200
        assert response.get_json()['url'] == 'https://test.piefed.local/stored.png'

    def test_deleting_an_image_answers_ok(self, signed_in, monkeypatch):
        deleted = []
        monkeypatch.setattr('app.api.alpha.utils.upload.process_file_delete',
                            lambda url, user_id=None: deleted.append((url, user_id)))

        response = signed_in.client.post('/api/alpha/image/delete',
                                         json={'file': 'https://test.piefed.local/x.png'},
                                         headers=signed_in.headers)

        assert response.status_code == 200
        assert response.get_json()['result'] == 'ok'
        # The file named in the request, deleted on behalf of the user who signed it: the one thing this route can get
        # wrong is to delete another user's file.
        assert deleted == [('https://test.piefed.local/x.png', signed_in.baseline.user1.id)]

    def test_an_unauthenticated_delete_is_refused(self, signed_in, monkeypatch):
        deleted = []
        monkeypatch.setattr('app.api.alpha.utils.upload.process_file_delete',
                            lambda url, user_id=None: deleted.append((url, user_id)))

        response = signed_in.client.post('/api/alpha/image/delete',
                                         json={'file': 'https://test.piefed.local/x.png'})

        assert response.status_code != 200
        assert deleted == []
