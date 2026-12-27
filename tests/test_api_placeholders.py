"""The alpha API's placeholders for Lemmy v3 paths that it doesn't implement, and for user/mention, which was renamed.
They answer 400 in alpha's format, {code, message, status}, and also carry the older `error`, so an app that reads
either one works.
"""
import pytest

pytestmark = pytest.mark.usefixtures('site')

PLACEHOLDERS = [('POST', '/api/alpha/site'), ('PUT', '/api/alpha/site'), ('PUT', '/api/alpha/community/hide'),
                ('POST', '/api/alpha/community/remove'), ('POST', '/api/alpha/community/transfer'),
                ('POST', '/api/alpha/user/delete_account'), ('GET', '/api/alpha/user/validate_auth'),
                ('POST', '/api/alpha/admin/add'), ('POST', '/api/alpha/admin/purge/post'),
                ('PUT', '/api/alpha/custom_emoji'), ('POST', '/api/alpha/custom_emoji/delete')]


@pytest.mark.parametrize('method, path', PLACEHOLDERS, ids=[f'{m} {p}' for m, p in PLACEHOLDERS])
def test_a_placeholder_answers_in_alphas_format_and_keeps_error(app, method, path):
    response = app.test_client().open(path, method=method)
    body = response.get_json()
    assert response.status_code == 400
    assert body == {'code': 400, 'message': 'not_yet_implemented', 'status': 'Bad Request',
                    'error': 'not_yet_implemented'}


def test_the_renamed_mention_path_says_so_in_alphas_format(app):
    body = app.test_client().get('/api/alpha/user/mention').get_json()
    assert body == {'code': 400, 'message': 'renamed to user/mentions', 'status': 'Bad Request',
                    'error': 'renamed to user/mentions'}
